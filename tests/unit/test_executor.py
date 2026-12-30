"""Failover rules, checked against scripted providers. See SPEC section 5."""

import asyncio
from collections.abc import AsyncGenerator
from decimal import Decimal
from typing import Any

import pytest
from opentelemetry.trace import NoOpTracer

from gateway.catalog import (
    Capability,
    Catalog,
    ModelSpec,
    Pricing,
    Provider,
    ProviderKind,
    Route,
    Target,
)
from gateway.domain.chat import (
    ChatRequest,
    Event,
    Finish,
    FinishReason,
    TextDelta,
    Usage,
)
from gateway.domain.errors import Failure, GatewayError, ProviderError
from gateway.providers.base import UpstreamCall
from gateway.routing.breaker import CircuitBreaker
from gateway.routing.estimate import TokenEstimator
from gateway.routing.executor import Execution, Executor
from gateway.routing.planner import make_plan

type Step = Event | ProviderError | float  # a float is a pause in seconds
ANSWER: list[Step] = [
    TextDelta("Hel"),
    TextDelta("lo"),
    Finish(FinishReason.STOP),
    Usage(5, output=2),
]
FREE = Pricing(input=Decimal(0), cache_read=Decimal(0), cache_write=Decimal(0), output=Decimal(0))


class Scripted:
    def __init__(self) -> None:
        self.scripts: dict[str, list[Step]] = {}
        self.calls: list[str] = []
        self.seen: list[ChatRequest] = []

    def unsupported(self, request: ChatRequest) -> set[str]:
        return {"seed"} if request.seed is not None else set()

    async def stream(self, call: UpstreamCall) -> AsyncGenerator[Event]:
        self.calls.append(call.model)
        self.seen.append(call.request)
        for step in self.scripts.get(call.model, ANSWER):
            if isinstance(step, ProviderError):
                raise step
            if isinstance(step, int | float):
                await asyncio.sleep(step)
            else:
                yield step


class World:
    def __init__(self, models: str = "ab", windows: dict[str, int] | None = None) -> None:
        self.provider = Scripted()
        self.cooldowns: dict[str, float] = {}
        specs = {
            f"p/{m}": ModelSpec(
                context_window=(windows or {}).get(m, 100_000),
                max_output=1000,
                capabilities=frozenset({Capability.TOOLS}) if m == "a" else frozenset(),
                price_per_mtok=FREE,
            )
            for m in models
        }
        targets = tuple(
            Target(model=m, first_token_timeout_s=0.05, idle_timeout_s=0.05) for m in specs
        )
        self.catalog = Catalog(
            providers={"p": Provider(kind=ProviderKind.OPENAI, base_url="http://x")},
            models=specs,
            routes={"r": Route(targets=targets, default_max_tokens=100, deadline_s=2)},
        )
        self.breakers = {m: CircuitBreaker() for m in specs}
        self.executor = Executor(
            {"p": self.provider}, self.breakers, NoOpTracer(), self.cooldowns.__setitem__
        )

    def start(self, *, cooling: set[str] | None = None, **fields: Any) -> Execution:
        body = {"model": "r", "messages": [{"role": "user", "content": "Hi"}], **fields}
        request = ChatRequest.model_validate(body)
        plan = make_plan(self.catalog, TokenEstimator(), request)
        return self.executor.run(plan, request, cooling or set())

    async def ask(self, **fields: Any) -> tuple[str, Execution]:
        execution = self.start(**fields)
        try:
            await execution.open()
            events = [e async for e in execution.events()]
        finally:
            await execution.aclose()
        return "".join(e.text for e in events if isinstance(e, TextDelta)), execution


def results(execution: Execution) -> list[tuple[str, str | None]]:
    return [(a.candidate.model, a.result) for a in execution.attempts]


@pytest.mark.parametrize("stream", [True, False])
async def test_primary_answers_when_healthy(stream: bool) -> None:
    world = World()
    text, execution = await world.ask(stream=stream)
    assert text == "Hello"
    assert results(execution) == [("a", "ok")]


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize(
    "failure", [f for f in Failure if f not in {Failure.INVALID_REQUEST, Failure.CONTEXT_LENGTH}]
)
async def test_failover_before_commit(failure: Failure, stream: bool) -> None:
    world = World()
    world.provider.scripts["a"] = [Usage(5), ProviderError(failure, "x")]
    text, execution = await world.ask(stream=stream)
    assert text == "Hello"
    assert results(execution) == [("a", failure), ("b", "ok")]


async def test_invalid_request_goes_straight_back() -> None:
    world = World()
    world.provider.scripts["a"] = [ProviderError(Failure.INVALID_REQUEST, "bad schema")]
    with pytest.raises(GatewayError, match="bad schema") as caught:
        await world.ask()
    assert caught.value.status == 400
    assert world.provider.calls == ["a"]


async def test_refusal_is_an_answer() -> None:
    world = World()
    world.provider.scripts["a"] = [Finish(FinishReason.CONTENT_FILTER), Usage(5)]
    _, execution = await world.ask(stream=True)
    assert results(execution) == [("a", "ok")]


async def test_context_overflow_needs_a_larger_window() -> None:
    world = World("abc", windows={"a": 50_000, "b": 50_000, "c": 90_000})
    world.provider.scripts["a"] = [ProviderError(Failure.CONTEXT_LENGTH, "too long")]
    await world.ask()
    assert world.provider.calls == ["a", "c"]


async def test_no_switch_after_the_first_token() -> None:
    world = World()
    world.provider.scripts["a"] = [TextDelta("Hel"), ProviderError(Failure.UNAVAILABLE, "x")]
    execution = world.start(stream=True)
    await execution.open()
    seen: list[Event] = []
    with pytest.raises(ProviderError):
        async for event in execution.events():
            seen.append(event)
    assert seen == [TextDelta("Hel")]
    assert world.provider.calls == ["a"]


async def test_without_streaming_even_a_late_failure_is_hidden() -> None:
    world = World()
    world.provider.scripts["a"] = [TextDelta("Hel"), ProviderError(Failure.UNAVAILABLE, "x")]
    text, _ = await world.ask(stream=False)
    assert text == "Hello"
    assert world.provider.calls == ["a", "b"]


async def test_slow_first_token_fails_over() -> None:
    world = World()
    world.provider.scripts["a"] = [5.0, *ANSWER]
    text, execution = await world.ask(stream=True)
    assert text == "Hello"
    assert results(execution)[0] == ("a", Failure.TIMEOUT)


async def test_stall_after_commit_is_an_error() -> None:
    world = World()
    world.provider.scripts["a"] = [TextDelta("Hel"), 5.0]
    with pytest.raises(ProviderError) as caught:
        await world.ask(stream=True)
    assert caught.value.failure is Failure.TIMEOUT


async def test_missing_usage_report_does_not_spoil_a_complete_answer() -> None:
    world = World()
    finish = Finish(FinishReason.STOP)
    world.provider.scripts["a"] = [TextDelta("Hi"), finish, ProviderError(Failure.UNAVAILABLE, "")]
    text, execution = await world.ask(stream=True)
    assert text == "Hi"
    assert results(execution) == [("a", "ok")]


async def test_adapter_bug_does_not_break_the_request() -> None:
    world = World()

    class Broken(Scripted):
        async def stream(self, call: UpstreamCall) -> AsyncGenerator[Event]:
            if call.model == "a":
                raise KeyError("new field")
            async for event in super().stream(call):
                yield event

    world.executor.adapters = {"p": Broken()}
    text, _ = await world.ask()
    assert text == "Hello"


async def test_open_breaker_skips_the_target() -> None:
    world = World()
    world.provider.scripts["a"] = [ProviderError(Failure.UNAVAILABLE, "x")]
    for _ in range(10):
        await world.ask()
    world.provider.calls.clear()
    await world.ask()
    assert world.provider.calls == ["b"]


async def test_rate_limits_cool_down_without_blaming_the_provider() -> None:
    world = World()
    error = ProviderError(Failure.RATE_LIMITED, "x", retry_after_s=7)
    world.provider.scripts["a"] = [error]
    for _ in range(20):
        await world.ask()
    assert world.cooldowns == {"p/a": 7}
    assert world.breakers["p/a"].state == 0


async def test_cooling_target_is_skipped() -> None:
    world = World()
    execution = world.start(cooling={"p/a"})
    await execution.open()
    await execution.aclose()
    assert world.provider.calls == ["b"]


async def test_tries_anyway_when_everything_is_cooling() -> None:
    world = World()
    execution = world.start(cooling={"p/a", "p/b"})
    await execution.open()
    await execution.aclose()
    assert world.provider.calls == ["a"]


async def test_single_target_is_retried_once() -> None:
    world = World("a")
    world.provider.scripts["a"] = [ProviderError(Failure.UNAVAILABLE, "x")]
    with pytest.raises(GatewayError) as caught:
        await world.ask()
    assert world.provider.calls == ["a", "a"]
    assert caught.value.status == 503
    assert caught.value.headers["x-should-retry"] == "false"


async def test_our_bad_credentials_are_not_the_clients_fault() -> None:
    world = World("a")
    world.provider.scripts["a"] = [ProviderError(Failure.MISCONFIGURED, "bad key", status=401)]
    with pytest.raises(GatewayError) as caught:
        await world.ask()
    assert caught.value.status == 502


async def test_client_leaving_cancels_the_attempt() -> None:
    world = World()
    world.provider.scripts["a"] = [0.04, *ANSWER]
    execution = world.start(stream=True)
    task = asyncio.create_task(execution.open())
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await execution.aclose()
    assert results(execution) == [("a", "cancelled")]
    assert execution.current.may_be_billed


async def test_dropped_parameters_are_reported_and_removed() -> None:
    world = World()
    _, execution = await world.ask(seed=1, temperature=0.5)
    assert execution.current.dropped == {"seed"}
    assert world.provider.seen[0].seed is None
    assert world.provider.seen[0].temperature == 0.5


async def test_targets_lacking_a_feature_are_never_called() -> None:
    world = World("ba")
    tool = {"type": "function", "function": {"name": "f"}}
    await world.ask(tools=[tool])
    assert world.provider.calls == ["a"]


def test_feature_nobody_supports() -> None:
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}}
    with pytest.raises(GatewayError, match="supports: vision"):
        World().start(messages=[{"role": "user", "content": [image]}])


def test_prompt_too_long_for_everyone() -> None:
    with pytest.raises(GatewayError) as caught:
        World().start(messages=[{"role": "user", "content": "x" * 1_000_000}])
    assert caught.value.code == "context_length_exceeded"


async def test_pinned_model_never_falls_back() -> None:
    world = World()
    world.provider.scripts["a"] = [ProviderError(Failure.UNAVAILABLE, "x")]
    with pytest.raises(GatewayError):
        await world.ask(model="p/a")
    assert set(world.provider.calls) == {"a"}
