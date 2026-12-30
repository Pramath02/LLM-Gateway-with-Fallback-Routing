"""Every adapter must turn its vendor's stream into the same events."""

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx2 as httpx
import pytest

from fake_provider.app import create_app
from gateway.catalog import Provider, ProviderKind
from gateway.domain.chat import (
    ChatRequest,
    Event,
    Finish,
    FinishReason,
    RefusalDelta,
    TextDelta,
    ToolCallDelta,
    Usage,
)
from gateway.domain.errors import Failure, ProviderError
from gateway.providers.base import ProviderAdapter, UpstreamCall
from gateway.providers.registry import open_adapters
from tests.servers import serve

KINDS = ["openai", "anthropic", "ollama"]
TOOL: dict[str, Any] = {
    "type": "function",
    "function": {"name": "get_weather", "parameters": {"type": "object", "properties": {}}},
}


class Harness:
    def __init__(self, adapters: dict[str, ProviderAdapter], control: httpx.AsyncClient) -> None:
        self.adapters = adapters
        self.control = control

    async def run(self, kind: str, mode: str = "ok", **request: Any) -> list[Event]:
        await self.control.put("/control/m", json={"mode": mode})
        body = {"model": "x", "messages": [{"role": "user", "content": "Hi"}], **request}
        call = UpstreamCall("m", ChatRequest.model_validate(body), 100, 8192, {})
        return [event async for event in self.adapters[kind].stream(call)]

    async def sent(self) -> dict[str, Any]:
        return (await self.control.get("/control/m")).json()["last_body"]


@pytest.fixture
async def harness() -> AsyncIterator[Harness]:
    async with serve(create_app()) as url:
        providers = {
            kind: Provider(kind=ProviderKind(kind), base_url=url + ("/v1" * (kind == "openai")))
            for kind in KINDS
        }
        async with open_adapters(providers, {}) as adapters, httpx.AsyncClient(base_url=url) as c:
            yield Harness(adapters, c)


@pytest.mark.parametrize("kind", KINDS)
async def test_text(harness: Harness, kind: str) -> None:
    events = await harness.run(kind)
    text = "".join(e.text for e in events if isinstance(e, TextDelta))
    assert text.startswith("Hello from m.")
    assert isinstance(events[-2], Finish)
    assert events[-2].reason is FinishReason.STOP
    assert isinstance(events[-1], Usage)
    assert events[-1].output == 12
    assert events[-1].prompt > 0


@pytest.mark.parametrize("kind", KINDS)
async def test_tool_conversation(harness: Harness, kind: str) -> None:
    events = await harness.run(kind, tools=[TOOL])
    pieces = [e for e in events if isinstance(e, ToolCallDelta)]
    assert {p.index for p in pieces} == {0}
    assert pieces[0].name == "get_weather"
    assert pieces[0].id
    arguments = "".join(p.arguments for p in pieces)
    assert json.loads(arguments) == {"city": "Paris"}
    assert Finish(FinishReason.TOOL_CALLS) in events

    function = {"name": "get_weather", "arguments": arguments}
    call = {"id": pieces[0].id, "type": "function", "function": function}
    history = [
        {"role": "user", "content": "Weather?"},
        {"role": "assistant", "content": None, "tool_calls": [call]},
        {"role": "tool", "tool_call_id": pieces[0].id, "content": "Sunny"},
    ]
    events = await harness.run(kind, tools=[TOOL], messages=history)
    assert any(isinstance(e, TextDelta) for e in events)


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize(
    ("mode", "failure"),
    [
        ("server_error", Failure.UNAVAILABLE),
        ("overloaded", Failure.OVERLOADED),
        ("rate_limited", Failure.RATE_LIMITED),
        ("bad_credentials", Failure.MISCONFIGURED),
        ("invalid_request", Failure.INVALID_REQUEST),
        ("die_mid_stream", Failure.UNAVAILABLE),
    ],
)
async def test_failures(harness: Harness, kind: str, mode: str, failure: Failure) -> None:
    with pytest.raises(ProviderError) as caught:
        await harness.run(kind, mode)
    assert caught.value.failure is failure
    if mode == "rate_limited":
        assert caught.value.retry_after_s == 7


@pytest.mark.parametrize("kind", ["openai", "anthropic"])
@pytest.mark.parametrize(
    ("mode", "failure"),
    [("quota", Failure.QUOTA), ("context_length", Failure.CONTEXT_LENGTH)],
)
async def test_failures_hidden_in_the_body(
    harness: Harness, kind: str, mode: str, failure: Failure
) -> None:
    with pytest.raises(ProviderError) as caught:
        await harness.run(kind, mode)
    assert caught.value.failure is failure


@pytest.mark.parametrize("kind", KINDS)
async def test_error_inside_a_successful_response(harness: Harness, kind: str) -> None:
    with pytest.raises(ProviderError) as caught:
        await harness.run(kind, "error_in_stream")
    assert caught.value.failure.is_unhealthy


async def test_refusals(harness: Harness) -> None:
    openai = await harness.run("openai", "refuse")
    assert any(isinstance(e, RefusalDelta) for e in openai)
    assert Finish(FinishReason.CONTENT_FILTER) in await harness.run("anthropic", "refuse")


async def test_unreachable_provider() -> None:
    provider = Provider(kind=ProviderKind.OPENAI, base_url="http://127.0.0.1:1")
    request = ChatRequest.model_validate(
        {"model": "x", "messages": [{"role": "user", "content": "Hi"}]}
    )
    async with open_adapters({"p": provider}, {}) as adapters:
        with pytest.raises(ProviderError) as caught:
            await anext(adapters["p"].stream(UpstreamCall("m", request, 10, 100, {})))
    assert caught.value.failure is Failure.UNAVAILABLE


async def test_anthropic_request(harness: Harness) -> None:
    def call(id_: str) -> dict[str, Any]:
        return {"id": id_, "type": "function", "function": {"name": "f", "arguments": "{}"}}

    await harness.run(
        "anthropic",
        messages=[
            {"role": "system", "content": "Be brief."},
            {"role": "user", "content": "Go"},
            {"role": "assistant", "tool_calls": [call("a"), call("b")]},
            {"role": "tool", "tool_call_id": "a", "content": "1"},
            {"role": "tool", "tool_call_id": "b", "content": "2"},
        ],
        tools=[TOOL],
        tool_choice="required",
        parallel_tool_calls=False,
        stop="END",
    )
    sent = await harness.sent()
    assert sent["system"] == "Be brief."
    assert sent["max_tokens"] == 100
    assert sent["stop_sequences"] == ["END"]
    assert sent["tool_choice"] == {"type": "any", "disable_parallel_tool_use": True}
    assert [m["role"] for m in sent["messages"]] == ["user", "assistant", "user"]
    assert [b["tool_use_id"] for b in sent["messages"][2]["content"]] == ["a", "b"]


async def test_ollama_context_size_is_explicit(harness: Harness) -> None:
    await harness.run("ollama", seed=1)
    assert (await harness.sent())["options"] == {"num_ctx": 8192, "num_predict": 100, "seed": 1}


async def test_openai_request_asks_for_usage(harness: Harness) -> None:
    await harness.run("openai", max_tokens=5)
    sent = await harness.sent()
    assert sent["stream_options"] == {"include_usage": True}
    assert sent["max_completion_tokens"] == 100
    assert "max_tokens" not in sent


def test_openai_cached_tokens_are_not_counted_twice() -> None:
    from gateway.providers.openai import _usage  # pyright: ignore[reportPrivateUsage]

    raw = {
        "prompt_tokens": 100,
        "completion_tokens": 5,
        "prompt_tokens_details": {"cached_tokens": 60, "cache_write_tokens": 10},
    }
    assert _usage(raw) == Usage(input=30, cache_read=60, cache_write=10, output=5)
