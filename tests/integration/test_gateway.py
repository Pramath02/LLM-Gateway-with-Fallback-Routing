"""The whole gateway, called through the official OpenAI library."""

import asyncio
from collections.abc import AsyncIterator, Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx2 as httpx
import openai
import pytest
from redis.asyncio import Redis

from fake_provider.app import create_app as create_fake
from gateway.catalog import load_catalog
from gateway.config import Settings
from gateway.ledger.repository import Repository
from gateway.ledger.writer import LedgerWriter
from gateway.main import create_app
from tests.servers import serve

ASK: Any = {"model": "smart", "messages": [{"role": "user", "content": "Hi"}]}


class World:
    def __init__(self, url: str, admin: httpx.AsyncClient, provider: httpx.AsyncClient) -> None:
        self.url = url
        self.admin = admin
        self.provider = provider
        self.team_id = ""

    async def key(self, **team: Any) -> str:
        body = {"name": "search", "monthly_budget_usd": "10", **team}
        response = await self.admin.post("/teams", json=body)
        assert response.status_code == 201, response.text
        self.team_id = response.json()["id"]
        created = await self.admin.post("/keys", json={"team_id": self.team_id, "name": "test"})
        return created.json()["key"]

    async def client(self, **team: Any) -> openai.AsyncOpenAI:
        key = await self.key(**team)
        return openai.AsyncOpenAI(base_url=f"{self.url}/v1", api_key=key, max_retries=0)

    async def set(self, model: str, **behaviour: Any) -> None:
        await self.provider.put(f"/control/{model}", json=behaviour)

    async def state(self, model: str) -> dict[str, Any]:
        return (await self.provider.get(f"/control/{model}")).json()

    async def usage(self, until: Callable[[dict[str, Any]], bool]) -> dict[str, Any]:
        usage: dict[str, Any] = {}
        for _ in range(100):
            response = await self.admin.get("/usage", params={"team_id": self.team_id})
            usage = response.json()
            if until(usage):
                return usage
            await asyncio.sleep(0.05)
        raise AssertionError(f"usage never arrived: {usage}")


@pytest.fixture
async def world(settings: Settings, redis: Redis, repository: Repository) -> AsyncIterator[World]:
    catalog = load_catalog(Path(__file__).parents[2] / "catalog.yaml")
    async with serve(create_fake()) as fake:
        settings.provider_base_urls = {
            "fake-openai": f"{fake}/v1",
            "fake-anthropic": fake,
            "fake-ollama": fake,
        }
        async with serve(create_app(catalog, settings)) as url:
            headers = {"authorization": "Bearer admin"}
            async with (
                httpx.AsyncClient(base_url=f"{url}/admin/v1", headers=headers) as admin,
                httpx.AsyncClient(base_url=fake) as provider,
            ):
                yield World(url, admin, provider)


async def test_answer_and_ledger(world: World) -> None:
    client = await world.client()
    raw = await client.chat.completions.with_raw_response.create(**ASK)
    answer = raw.parse()
    assert (answer.choices[0].message.content or "").startswith("Hello from primary")
    assert answer.model == raw.headers["x-gateway-served-by"] == "fake-openai/primary"
    assert raw.headers["x-gateway-attempts"] == "1"
    assert int(raw.headers["x-ratelimit-remaining-requests"]) == 59

    assert answer.usage
    details = answer.usage.prompt_tokens_details
    cached = (details.cached_tokens if details else 0) or 0
    dollars = (
        (answer.usage.prompt_tokens - cached) * Decimal("2.00")
        + cached * Decimal("0.20")
        + answer.usage.completion_tokens * Decimal("10.00")
    ) / 1_000_000
    usage = await world.usage(lambda u: bool(u["models"]))
    assert Decimal(usage["cost_usd"]) == dollars


async def test_streaming(world: World) -> None:
    client = await world.client()
    stream = await client.chat.completions.create(
        **ASK, stream=True, stream_options={"include_usage": True}
    )
    chunks = [chunk async for chunk in stream]
    text = "".join(c.choices[0].delta.content or "" for c in chunks if c.choices)
    assert text.startswith("Hello from primary")
    assert chunks[-1].usage
    assert chunks[-1].usage.completion_tokens == 12


@pytest.mark.parametrize("mode", ["server_error", "rate_limited", "quota", "error_in_stream"])
async def test_failover_is_invisible(world: World, mode: str) -> None:
    client = await world.client()
    await world.set("primary", mode=mode)
    raw = await client.chat.completions.with_raw_response.create(**ASK, stream=True)
    assert raw.headers["x-gateway-served-by"] == "fake-anthropic/backup"
    assert raw.headers["x-gateway-attempts"] == "2"
    text = "".join([c.choices[0].delta.content or "" async for c in raw.parse()])
    assert text.startswith("Hello from backup")


async def test_local_model_is_the_last_resort(world: World) -> None:
    client = await world.client()
    await world.set("primary", mode="overloaded")
    await world.set("backup", mode="overloaded")
    answer = await client.chat.completions.create(**ASK)
    assert answer.model == "fake-ollama/local"


async def test_everything_down(world: World) -> None:
    client = await world.client()
    for model in ("primary", "backup", "local"):
        await world.set(model, mode="server_error")
    with pytest.raises(openai.InternalServerError) as caught:
        await client.chat.completions.create(**ASK)
    assert caught.value.status_code == 503
    assert caught.value.response.headers["x-should-retry"] == "false"


async def test_a_broken_stream_never_looks_complete(world: World) -> None:
    key = await world.key()
    await world.set("primary", mode="die_mid_stream")
    async with (
        httpx.AsyncClient(headers={"authorization": f"Bearer {key}"}) as http,
        http.stream("POST", f"{world.url}/v1/chat/completions", json={**ASK, "stream": True}) as r,
    ):
        body = (await r.aread()).decode()
    assert "Hello" in body
    assert "stream_interrupted" in body
    assert "[DONE]" not in body
    assert (await world.state("backup"))["calls"] == 0
    # The tokens already delivered are still paid for.
    usage = await world.usage(lambda u: bool(u["models"]))
    assert usage["models"][0]["output_tokens"] > 0


@pytest.mark.parametrize("stream", [True, False])
async def test_client_leaving_stops_the_provider(world: World, stream: bool) -> None:
    key = await world.key()
    await world.set("primary", chunk_delay_s=0.1, words=200)
    async with httpx.AsyncClient(headers={"authorization": f"Bearer {key}"}) as http:
        with pytest.raises(TimeoutError):
            async with (
                asyncio.timeout(0.5),
                http.stream(
                    "POST", f"{world.url}/v1/chat/completions", json={**ASK, "stream": stream}
                ) as response,
            ):
                await response.aread()
    for _ in range(40):
        if (await world.state("primary"))["disconnects"]:
            break
        await asyncio.sleep(0.05)
    assert (await world.state("primary"))["disconnects"] == 1
    usage = await world.usage(lambda u: bool(u["models"]))
    assert Decimal(usage["cost_usd"]) > 0


async def test_tools(world: World) -> None:
    client = await world.client()
    tools: Any = [{"type": "function", "function": {"name": "weather", "parameters": {}}}]
    for down in ([], ["primary"], ["primary", "backup"]):
        for model in down:
            await world.set(model, mode="server_error")
        answer = await client.chat.completions.create(**ASK, tools=tools)
        message = answer.choices[0].message
        assert answer.choices[0].finish_reason == "tool_calls"
        assert message.tool_calls
        call: Any = message.tool_calls[0]
        assert call.function.name == "weather"
        assert call.function.arguments.replace(" ", "") == '{"city":"Paris"}'
        history = [
            *ASK["messages"],
            message.model_dump(),
            {"role": "tool", "tool_call_id": call.id, "content": "Sunny"},
        ]
        final = await client.chat.completions.create(model="smart", messages=history, tools=tools)
        assert final.choices[0].message.content


async def test_budget_exhausted_is_not_retryable(world: World) -> None:
    client = await world.client(monthly_budget_usd="0.0001")
    with pytest.raises(openai.APIStatusError) as caught:
        await client.chat.completions.create(**ASK)
    assert caught.value.status_code == 402


async def test_rate_limit(world: World) -> None:
    client = await world.client(requests_per_minute=1)
    await client.chat.completions.create(**ASK)
    with pytest.raises(openai.RateLimitError) as caught:
        await client.chat.completions.create(**ASK)
    assert int(caught.value.response.headers["retry-after"]) > 0


async def test_routes_are_restricted(world: World) -> None:
    client = await world.client(allowed_routes=["local"])
    assert [m.id for m in (await client.models.list()).data] == ["local"]
    with pytest.raises(openai.PermissionDeniedError):
        await client.chat.completions.create(**ASK)


async def test_revoked_key_stops_at_once(world: World) -> None:
    client = await world.client()
    await client.models.list()
    await world.admin.delete(f"/keys/{client.api_key.split('_')[1]}")
    with pytest.raises(openai.AuthenticationError):
        await client.models.list()


async def test_team_changes_apply_at_once(world: World) -> None:
    client = await world.client()
    await client.chat.completions.create(**ASK)
    path = f"/teams/{world.team_id}"
    changed = await world.admin.patch(path, json={"monthly_budget_usd": "0.0001"})
    assert changed.json()["monthly_budget_usd"] == "0.0001"
    with pytest.raises(openai.APIStatusError) as caught:
        await client.chat.completions.create(**ASK)
    assert caught.value.status_code == 402


@pytest.mark.parametrize(
    ("change", "status"),
    [
        ({"model": "nope"}, 404),
        ({"messages": []}, 400),
        ({"temprature": 1}, 400),
        ({"n": 2}, 400),
        ({"max_tokens": 5, "max_completion_tokens": 5}, 400),
    ],
)
async def test_bad_requests(world: World, change: dict[str, Any], status: int) -> None:
    headers = {"authorization": f"Bearer {await world.key()}"}
    async with httpx.AsyncClient(headers=headers) as http:
        response = await http.post(f"{world.url}/v1/chat/completions", json={**ASK, **change})
    assert response.status_code == status
    assert response.json()["error"]["message"]


async def test_primary_down_under_load(world: World) -> None:
    """The headline promise: with the primary failing, at least 99.9% still succeed."""
    client = await world.client(requests_per_minute=1_000_000, tokens_per_minute=1_000_000_000)
    await world.set("primary", mode="server_error")
    gate = asyncio.Semaphore(50)

    async def one() -> str:
        async with gate:
            return (await client.chat.completions.create(**ASK)).model

    served = await asyncio.gather(*(one() for _ in range(1000)))
    assert set(served) == {"fake-anthropic/backup"}
    assert (await world.state("primary"))["calls"] < 100  # the breaker stopped the rest


async def test_replaying_usage_changes_nothing(
    world: World, redis: Redis, repository: Repository
) -> None:
    client = await world.client()
    await client.chat.completions.create(**ASK)
    before = await world.usage(lambda u: bool(u["models"]))
    from sqlalchemy import select

    from gateway.ledger.tables import usage_events

    async with repository._engine.connect() as db:  # pyright: ignore[reportPrivateUsage]
        rows = [dict(r) for r in (await db.execute(select(usage_events))).mappings()]
    await repository.save_usage(rows)
    assert await world.usage(lambda u: bool(u["models"])) == before


async def test_unreadable_events_are_set_aside(redis: Redis, repository: Repository) -> None:
    writer = LedgerWriter(redis, repository, "test")
    await writer.prepare()
    await redis.xadd("usage", {"event": "not json"})
    assert await writer.step() == 1
    assert await redis.xlen("usage") == 0
    assert await redis.xlen("usage:dead") == 1
