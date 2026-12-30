"""One chat request from admission to settlement."""

import asyncio
import json
import logging
from collections.abc import Coroutine
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from opentelemetry.trace import Tracer

from gateway.catalog import Catalog
from gateway.domain.chat import ChatRequest, Usage
from gateway.domain.errors import GatewayError
from gateway.domain.money import NANO_PER_USD, cost_nano, worst_case_nano
from gateway.domain.team import Principal
from gateway.limits.limiter import Demand, Grant, Limiter, Settlement
from gateway.routing.estimate import TokenEstimator
from gateway.routing.executor import Attempt, Execution, Executor
from gateway.routing.planner import Plan, make_plan
from gateway.telemetry import metrics

log = logging.getLogger(__name__)


class ChatService:
    def __init__(
        self, catalog: Catalog, limiter: Limiter, executor: Executor, tracer: Tracer
    ) -> None:
        self.catalog = catalog
        self.limiter = limiter
        self.executor = executor
        self.tracer = tracer
        self.estimator = TokenEstimator()
        self._background: set[asyncio.Task[None]] = set()

    async def begin(
        self, principal: Principal, request: ChatRequest, request_id: str, received: float
    ) -> "Conversation":
        """Check that the request may run and reserve what it needs, or raise GatewayError."""
        clock = asyncio.get_running_loop().time
        team = principal.team
        plan = make_plan(self.catalog, self.estimator, request)
        if not team.may_use(request.model):
            raise GatewayError(
                403, "model_not_allowed", f"Your team may not use '{request.model}'."
            )
        demand = Demand(
            request_id=request_id,
            # Rate limits smooth load, so expect a typical answer and correct it later.
            tokens=max(
                c.input_tokens + min(c.max_tokens, self.estimator.expected_output(c.id))
                for c in plan.candidates
            ),
            # Budgets protect money, so reserve for the longest answer from the dearest model.
            worst_case_nano=max(
                worst_case_nano(c.input_tokens, c.max_tokens, c.spec.price_per_mtok.prices)
                for c in plan.candidates
            ),
            deadline_s=plan.deadline_s,
            targets=tuple(c.id for c in plan.candidates),
        )
        started = clock()
        with self.tracer.start_as_current_span("admission") as span:
            span.set_attribute("gateway.team", team.name)
            grant = await self.limiter.admit(team, demand)
        now = clock()
        metrics.OVERHEAD.labels("admission").observe(now - started)
        metrics.OVERHEAD.labels("total").observe(now - received)
        execution = self.executor.run(plan, request, grant.cooling)
        return Conversation(self, principal, request_id, received, plan, grant, execution)

    def spawn(self, work: Coroutine[Any, Any, None]) -> None:
        """Run work that must finish even if the client has gone."""
        task = asyncio.create_task(work)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def drain(self) -> None:
        """Wait for settlements still under way."""
        if self._background:
            await asyncio.wait(self._background, timeout=10)


class Conversation:
    """An admitted request. Always call `close()`, whatever happens."""

    def __init__(
        self,
        service: ChatService,
        principal: Principal,
        request_id: str,
        received: float,
        plan: Plan,
        grant: Grant,
        execution: Execution,
    ) -> None:
        self._service = service
        self._principal = principal
        self._received = received
        self.request_id = request_id
        self.plan = plan
        self.grant = grant
        self.execution = execution
        self._closed = False
        metrics.IN_FLIGHT.inc()

    def close(self, outcome: str) -> None:
        """Stop the upstream call and settle in the background. Safe to repeat."""
        if self._closed:
            return
        self._closed = True
        metrics.IN_FLIGHT.dec()
        metrics.REQUESTS.labels(self.plan.route, self.grant.team.name, outcome).inc()
        elapsed = asyncio.get_running_loop().time() - self._received
        metrics.DURATION.labels(self.plan.route).observe(elapsed)
        self._service.spawn(self._settle())

    def usage_of(self, attempt: Attempt) -> tuple[Usage, bool]:
        """Return what an attempt used, and whether that is an estimate."""
        if attempt.finished and attempt.usage:
            return attempt.usage, False
        if not attempt.may_be_billed:
            return Usage(), False
        # Interrupted: trust what was reported and estimate the rest.
        known = attempt.usage or Usage(input=attempt.candidate.input_tokens)
        output = self._service.estimator.output_tokens(attempt.candidate.id, attempt.output_bytes)
        return (
            Usage(known.input, known.cache_read, known.cache_write, max(known.output, output)),
            True,
        )

    async def _settle(self) -> None:
        with self._service.tracer.start_as_current_span("settlement") as span:
            await self.execution.aclose()
            now = datetime.now(UTC).isoformat()
            tokens = cost = 0
            rows: list[dict[str, Any]] = []
            for number, attempt in enumerate(self.execution.attempts, start=1):
                usage, estimated = self.usage_of(attempt)
                prices = attempt.candidate.spec.price_per_mtok.prices
                price = cost_nano(usage, prices)
                tokens += usage.total
                cost += price
                self._observe(attempt, usage, price, estimated=estimated)
                rows.append(
                    {
                        "request_id": self.request_id,
                        "attempt": number,
                        "team_id": self.grant.team.id,
                        "key_id": self._principal.key_id,
                        "period": self.grant.period,
                        "route": self.plan.route,
                        "model": attempt.candidate.id,
                        "result": attempt.result,
                        "input_tokens": usage.input,
                        "cache_read_tokens": usage.cache_read,
                        "cache_write_tokens": usage.cache_write,
                        "output_tokens": usage.output,
                        "cost_nano": price,
                        "prices": {
                            "input": str(prices.input),
                            "cache_read": str(prices.cache_read),
                            "cache_write": str(prices.cache_write),
                            "output": str(prices.output),
                        },
                        "estimated": estimated,
                        "first_token_s": attempt.first_token_s,
                        "duration_s": attempt.duration_s,
                        "created_at": now,
                    }
                )
            span.set_attribute("gateway.cost_usd", cost / NANO_PER_USD)
            await self._service.limiter.settle(
                Settlement(self.grant, tokens, cost, json.dumps(rows))
            )

    def _observe(self, attempt: Attempt, usage: Usage, price: int, *, estimated: bool) -> None:
        team, model = self.grant.team.name, attempt.candidate.id
        for kind in ("input", "cache_read", "cache_write", "output"):
            if count := getattr(usage, kind):
                metrics.TOKENS.labels(team, model, kind).inc(count)
        if price:
            metrics.COST.labels(team, model).inc(price / NANO_PER_USD)
        if not estimated and attempt.result == "ok":
            estimator = self._service.estimator
            estimator.learn_output(model, usage.output)
            if self.execution.request.image_count == 0:
                estimator.learn(model, self.plan.text_bytes, usage.prompt)


def new_request_id() -> str:
    return uuid4().hex
