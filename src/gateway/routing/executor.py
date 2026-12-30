"""Runs a plan: tries targets in order until one commits to an answer.

A request has a commit point, after which another target can no longer take over. For a
streaming request it is the first piece of content, because the client is about to see
it. For any other request it is the complete answer.
"""

import asyncio
import logging
import random
import time
from collections.abc import AsyncGenerator, Callable, Mapping
from dataclasses import dataclass, field

from opentelemetry.trace import Span, SpanKind, Status, StatusCode, Tracer

from gateway.domain.chat import (
    ChatRequest,
    Event,
    Finish,
    RefusalDelta,
    TextDelta,
    ToolCallDelta,
    Usage,
)
from gateway.domain.errors import Failure, GatewayError, ProviderError
from gateway.providers.base import ProviderAdapter, UpstreamCall
from gateway.routing.breaker import CircuitBreaker, RetryBudget
from gateway.routing.planner import Candidate, Plan
from gateway.telemetry import metrics

log = logging.getLogger(__name__)

_MIN_ATTEMPT_S = 1.0
_MAX_COOLDOWN_S = 300.0
_DEFAULT_COOLDOWN_S = 10.0
_OPERATOR_COOLDOWN_S = 60.0
_RETRY_JITTER_S = 0.5


@dataclass
class Attempt:
    candidate: Candidate
    span: Span
    started: float
    result: str | None = None
    first_token_s: float | None = None
    duration_s: float = 0.0
    usage: Usage | None = None
    output_bytes: int = 0
    finished: bool = False
    dropped: set[str] = field(default_factory=set[str])

    def observe(self, event: Event) -> None:
        match event:
            case Usage():
                self.usage = event
            case TextDelta() | RefusalDelta():
                self.output_bytes += len(event.text.encode())
            case ToolCallDelta():
                self.output_bytes += len(event.arguments) + len(event.name or "")
            case Finish():
                self.finished = True

    @property
    def may_be_billed(self) -> bool:
        """Whether the provider did work, even if we got no complete answer."""
        return (
            self.usage is not None
            or self.output_bytes > 0
            or self.finished
            or self.result in {Failure.TIMEOUT, "cancelled"}
        )


class Executor:
    """Shared by all requests of a replica."""

    def __init__(
        self,
        adapters: Mapping[str, ProviderAdapter],
        breakers: Mapping[str, CircuitBreaker],
        tracer: Tracer,
        cool_down: Callable[[str, float], None],
    ) -> None:
        self.adapters = adapters
        self.breakers = breakers
        self.tracer = tracer
        self.cool_down = cool_down
        self.retries = RetryBudget()

    def run(self, plan: Plan, request: ChatRequest, cooling: set[str]) -> "Execution":
        return Execution(self, plan, request, cooling)


class Execution:
    """One request's journey through its plan. Always call `aclose()` when done."""

    def __init__(
        self, executor: Executor, plan: Plan, request: ChatRequest, cooling: set[str]
    ) -> None:
        self._executor = executor
        self._plan = plan
        self._request = request
        self._cooling = cooling
        self._deadline = asyncio.get_running_loop().time() + plan.deadline_s
        self._stream: AsyncGenerator[Event] | None = None
        self._buffer: list[Event] = []
        self.attempts: list[Attempt] = []

    @property
    def current(self) -> Attempt:
        return self.attempts[-1]

    async def open(self) -> None:
        """Return once a target has committed. Raise GatewayError if none does."""
        self._executor.retries.deposit()
        candidates = list(self._plan.candidates)
        error: ProviderError | None = None

        while candidates and self._has_time():
            candidate = candidates.pop(0)
            if candidate.id in self._cooling:
                continue
            if not self._executor.breakers[candidate.id].allow():
                continue
            error = await self._try(candidate, error)
            if error is None:
                return
            if error.failure is Failure.CONTEXT_LENGTH:
                limit = candidate.spec.context_window
                candidates = [c for c in candidates if c.spec.context_window > limit]

        if error is None and self._has_time():
            # Everything is cooling down or has an open breaker. Trying costs little,
            # while refusing would turn a possible answer into a certain failure.
            error = await self._try(self._plan.candidates[0], None)
            if error is None:
                return

        if error and self._may_retry(error):
            await asyncio.sleep(random.uniform(0, _RETRY_JITTER_S))  # noqa: S311
            error = await self._try(self._plan.candidates[0], error)
            if error is None:
                return
        raise self._give_up(error)

    async def events(self) -> AsyncGenerator[Event]:
        """Yield the committed answer. Raise ProviderError if it breaks off."""
        for event in self._buffer:
            yield event
        self._buffer.clear()
        if self._stream is None:
            return
        try:
            while (event := await self._next(self.current)) is not None:
                yield event
        except ProviderError as exc:
            self._finish(self.current, exc)
            raise
        self._finish(self.current, None)

    async def aclose(self) -> None:
        """Release the upstream connection. An unfinished attempt counts as cancelled."""
        if self._stream is not None:
            await self._stream.aclose()
            self._stream = None
        if self.attempts and self.current.result is None:
            self._end(self.current, "cancelled")
            self._executor.breakers[self.current.candidate.id].abandoned()

    def _has_time(self) -> bool:
        return self._deadline - asyncio.get_running_loop().time() >= _MIN_ATTEMPT_S

    def _may_retry(self, error: ProviderError) -> bool:
        return (
            len(self._plan.candidates) == 1
            and len(self.attempts) == 1
            and error.failure in {Failure.UNAVAILABLE, Failure.OVERLOADED}
            and self._has_time()
            and self._executor.retries.take()
        )

    async def _try(
        self, candidate: Candidate, previous: ProviderError | None
    ) -> ProviderError | None:
        """Attempt one target. Return None if it committed, or the error if not."""
        if previous and self.current.candidate is not candidate:
            metrics.FAILOVERS.labels(
                self._plan.route, self.current.candidate.id, candidate.id, previous.failure
            ).inc()
        attempt = self._begin(candidate)
        adapter = self._executor.adapters[candidate.provider]
        attempt.dropped = adapter.unsupported(self._request) | {
            name
            for name in candidate.spec.unsupported_params
            if getattr(self._request, name, None) is not None
        }
        request = self._request
        if attempt.dropped:
            request = request.model_copy(update=dict.fromkeys(attempt.dropped))
        self._stream = adapter.stream(
            UpstreamCall(
                model=candidate.model,
                request=request,
                max_tokens=candidate.max_tokens,
                context_window=candidate.spec.context_window,
                defaults=candidate.spec.request_defaults,
            )
        )
        self._buffer.clear()
        try:
            while (event := await self._next(attempt)) is not None:
                self._buffer.append(event)
                if self._request.stream and not isinstance(event, Usage):
                    self._executor.breakers[candidate.id].succeeded()
                    return None
        except ProviderError as exc:
            await self._stream.aclose()
            self._stream = None
            self._finish(attempt, exc)
            if not exc.failure.allows_failover:
                raise self._give_up(exc) from exc
            return exc
        self._stream = None
        self._executor.breakers[candidate.id].succeeded()
        self._finish(attempt, None)
        return None

    async def _next(self, attempt: Attempt) -> Event | None:
        """Read one event, or None at the end, within whichever time limit applies."""
        assert self._stream is not None  # noqa: S101
        loop = asyncio.get_running_loop()
        target = attempt.candidate.target
        if attempt.first_token_s is None:
            limit = attempt.started + target.first_token_timeout_s
        else:
            limit = loop.time() + target.idle_timeout_s
        try:
            async with asyncio.timeout_at(min(limit, self._deadline)):
                event = await anext(self._stream)
        except StopAsyncIteration:
            return None
        except TimeoutError as exc:
            if attempt.finished:
                return None  # only the usage report was missing
            raise ProviderError(Failure.TIMEOUT, "no data within the time limit") from exc
        except ProviderError:
            if attempt.finished:
                return None
            raise
        except Exception as exc:
            # A vendor changed its format, or an adapter has a bug. Other targets still work.
            log.exception("adapter failed for %s", attempt.candidate.id)
            raise ProviderError(Failure.UNAVAILABLE, "unexpected provider response") from exc
        attempt.observe(event)
        if attempt.first_token_s is None and not isinstance(event, Usage):
            attempt.first_token_s = loop.time() - attempt.started
            metrics.FIRST_TOKEN.labels(attempt.candidate.provider, attempt.candidate.model).observe(
                attempt.first_token_s
            )
        return event

    def _begin(self, candidate: Candidate) -> Attempt:
        span = self._executor.tracer.start_span(
            f"chat {candidate.model}",
            kind=SpanKind.CLIENT,
            attributes={
                "gen_ai.operation.name": "chat",
                "gen_ai.provider.name": candidate.provider,
                "gen_ai.request.model": candidate.model,
                "gen_ai.request.max_tokens": candidate.max_tokens,
                "gateway.attempt": len(self.attempts) + 1,
            },
        )
        attempt = Attempt(candidate, span, asyncio.get_running_loop().time())
        self.attempts.append(attempt)
        return attempt

    def _finish(self, attempt: Attempt, error: ProviderError | None) -> None:
        if error is None:
            self._end(attempt, "ok")
            return
        self._end(attempt, error.failure)
        attempt.span.set_status(Status(StatusCode.ERROR, error.failure))
        candidate = attempt.candidate
        breaker = self._executor.breakers[candidate.id]
        if error.failure.is_unhealthy:
            breaker.failed()
        else:
            breaker.abandoned()
        if error.failure is Failure.RATE_LIMITED:
            wait = error.retry_after_s or _DEFAULT_COOLDOWN_S
            self._executor.cool_down(candidate.id, min(wait, _MAX_COOLDOWN_S))
        elif error.failure.needs_operator:
            log.error("%s needs attention: %s", candidate.id, error)
            self._executor.cool_down(candidate.id, _OPERATOR_COOLDOWN_S)

    def _end(self, attempt: Attempt, result: str) -> None:
        attempt.result = result
        attempt.duration_s = asyncio.get_running_loop().time() - attempt.started
        candidate = attempt.candidate
        metrics.ATTEMPTS.labels(candidate.provider, candidate.model, result).inc()
        attempt.span.set_attribute("gateway.result", result)
        if attempt.first_token_s is not None:
            attempt.span.set_attribute("gateway.first_token_s", attempt.first_token_s)
        if attempt.usage:
            attempt.span.set_attribute("gen_ai.usage.input_tokens", attempt.usage.prompt)
            attempt.span.set_attribute("gen_ai.usage.output_tokens", attempt.usage.output)
        attempt.span.end(time.time_ns())

    def _give_up(self, error: ProviderError | None) -> GatewayError:
        failure = error.failure if error else Failure.TIMEOUT
        if error and failure is Failure.INVALID_REQUEST:
            return GatewayError(400, "invalid_request", error.message)
        if error and failure is Failure.CONTEXT_LENGTH:
            return GatewayError(400, "context_length_exceeded", error.message)
        if error and {a.result for a in self.attempts} == {Failure.UNSUPPORTED}:
            return GatewayError(400, "unsupported_feature", error.message)
        # We have already retried, so ask client libraries not to repeat all of it.
        headers = {"x-should-retry": "false"}
        if {a.result for a in self.attempts} <= {Failure.MISCONFIGURED, Failure.QUOTA}:
            return GatewayError(
                502,
                "provider_misconfigured",
                "The gateway's own provider account was rejected. Contact its operator.",
                "server_error",
                headers,
            )
        tried = ", ".join(f"{a.candidate.id} ({a.result})" for a in self.attempts) or "none"
        return GatewayError(
            503,
            "all_providers_failed",
            f"No provider could answer. Tried: {tried}.",
            "server_error",
            headers,
        )
