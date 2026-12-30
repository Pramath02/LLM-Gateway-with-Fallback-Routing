"""Admission and settlement against real Redis."""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any, cast
from uuid import uuid4

import pytest
from hypothesis import HealthCheck, given
from hypothesis import settings as hypothesis_settings
from hypothesis import strategies as st
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import ConnectionError as RedisConnectionError

from gateway.domain.errors import GatewayError
from gateway.domain.team import Team
from gateway.limits.limiter import (
    USAGE_STREAM,
    Demand,
    Grant,
    Limiter,
    Settlement,
    budget_key,
    current_period,
)
from gateway.redis import connect
from tests.integration.conftest import REDIS_URL

TEAM = Team("t", "team", 1_000_000, 1_000_000_000, 1_000, frozenset({"*"}))


def demand(cost: int = 0, tokens: int = 1, deadline_s: float = 60) -> Demand:
    return Demand(uuid4().hex, tokens, cost, deadline_s, ("p/a", "p/b"))


async def nothing_spent(team_id: str, period: str) -> int:
    return 0


@pytest.fixture
async def limiter(redis: Redis) -> AsyncIterator[Limiter]:
    client = connect(REDIS_URL, timeout_s=0.25)  # `redis` has emptied the database
    yield Limiter(client, nothing_spent)
    await client.aclose()


async def budget(redis: Redis, team: Team = TEAM) -> tuple[int, int]:
    """Return what is spent and what is reserved."""
    raw = await cast(Any, redis.hgetall(budget_key(team.id, current_period())))
    return int(raw[b"spent"]), int(raw.get(b"reserved", 0))


async def refusal(limiter: Limiter, team: Team, wanted: Demand) -> GatewayError:
    with pytest.raises(GatewayError) as caught:
        await limiter.admit(team, wanted)
    return caught.value


async def test_concurrent_requests_cannot_overspend(limiter: Limiter, redis: Redis) -> None:
    """500 requests at once, against a budget that covers 50."""

    async def one() -> bool:
        try:
            grant = await limiter.admit(TEAM, demand(cost=20))
        except GatewayError as exc:
            assert exc.code in {"budget_exhausted", "budget_reserved"}
            return False
        await asyncio.sleep(0.05)
        await limiter.settle(Settlement(grant, 1, 20, "[]"))
        return True

    admitted = sum(await asyncio.gather(*(one() for _ in range(500))))
    assert admitted == 50
    assert await budget(redis) == (1000, 0)


async def test_unused_reservations_are_returned(limiter: Limiter, redis: Redis) -> None:
    grant = await limiter.admit(TEAM, demand(cost=900))
    assert await budget(redis) == (0, 900)
    assert (await refusal(limiter, TEAM, demand(cost=200))).code == "budget_reserved"
    await limiter.settle(Settlement(grant, 1, 10, "[]"))
    assert await budget(redis) == (10, 0)
    await limiter.admit(TEAM, demand(cost=200))


async def test_a_lost_reply_does_not_reserve_twice(limiter: Limiter, redis: Redis) -> None:
    team, wanted = replace(TEAM, requests_per_minute=60), demand(cost=300)
    for _ in range(2):
        assert (await limiter.admit(team, wanted)).requests_left == 59
    assert await budget(redis) == (0, 300)


async def test_one_hiccup_is_not_an_outage(limiter: Limiter) -> None:
    script = limiter._admit  # pyright: ignore[reportPrivateUsage]
    calls = 0

    async def flaky(*args: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RedisConnectionError
        return await script(*args)

    limiter._admit = cast(Any, flaky)  # pyright: ignore[reportPrivateUsage]
    assert (await limiter.admit(TEAM, demand())).reserved


async def test_settling_twice_charges_once(limiter: Limiter, redis: Redis) -> None:
    settlement = Settlement(await limiter.admit(TEAM, demand(cost=100)), 1, 70, "[]")
    await limiter.settle(settlement)
    await limiter.settle(settlement)
    assert await budget(redis) == (70, 0)
    assert await redis.xlen(USAGE_STREAM) == 1


async def test_a_crashed_replicas_reservation_expires(limiter: Limiter, redis: Redis) -> None:
    lost = demand(cost=900, deadline_s=-29.9)  # leases last 30 s beyond the deadline
    await limiter.admit(TEAM, lost)
    assert (await refusal(limiter, TEAM, demand(cost=900))).code == "budget_reserved"
    await asyncio.sleep(0.15)
    await limiter.admit(TEAM, demand(cost=900))
    assert await budget(redis) == (0, 900)


async def test_request_limit_says_when_to_return(limiter: Limiter) -> None:
    team = replace(TEAM, requests_per_minute=2)
    for _ in range(2):
        await limiter.admit(team, demand())
    error = await refusal(limiter, team, demand())
    assert error.status == 429
    assert 29 <= int(error.headers["retry-after"]) <= 30


async def test_token_limit_corrects_itself(limiter: Limiter) -> None:
    team = replace(TEAM, tokens_per_minute=100)
    grant = await limiter.admit(team, demand(tokens=60))
    assert (await refusal(limiter, team, demand(tokens=60))).status == 429
    await limiter.settle(Settlement(grant, 10, 0, "[]"))
    grant = await limiter.admit(team, demand(tokens=60))
    await limiter.settle(Settlement(grant, 200, 0, "[]"))  # far more than expected
    error = await refusal(limiter, team, demand(tokens=1))
    assert int(error.headers["retry-after"]) > 60


async def test_a_refusal_takes_nothing(limiter: Limiter) -> None:
    team = replace(TEAM, requests_per_minute=3)
    for _ in range(5):
        assert (await refusal(limiter, team, demand(cost=5000))).status == 402
    assert (await limiter.admit(team, demand())).requests_left == 2


async def test_impossible_request_is_not_a_rate_limit(limiter: Limiter) -> None:
    team = replace(TEAM, tokens_per_minute=100)
    assert (await refusal(limiter, team, demand(tokens=101))).status == 413


async def test_spending_is_reloaded_when_redis_is_empty(redis: Redis) -> None:
    async def load(team_id: str, period: str) -> int:
        return 990

    limiter = Limiter(redis, load)
    assert (await refusal(limiter, TEAM, demand(cost=20))).status == 402
    await limiter.admit(TEAM, demand(cost=10))


async def test_large_amounts_stay_exact(limiter: Limiter, redis: Redis) -> None:
    team = replace(TEAM, monthly_budget_nano=9_000_000_000_000_000)
    cost = 4_123_456_789_012_345
    grant = await limiter.admit(team, demand(cost=cost))
    assert (await budget(redis))[1] == cost
    await limiter.settle(Settlement(grant, 1, cost - 1, "[]"))
    assert await budget(redis) == (cost - 1, 0)


async def test_cooldowns_reach_other_replicas(redis: Redis) -> None:
    first, second = Limiter(redis, nothing_spent), Limiter(redis, nothing_spent)
    first.cool_down("p/a", 5)
    await asyncio.sleep(0.05)
    assert (await second.admit(TEAM, demand())).cooling == {"p/a"}


async def test_outage_limits_locally_then_refuses_then_recovers(redis: Redis) -> None:
    broken = Redis(host="127.0.0.1", port=1, retry=Retry(NoBackoff(), 0))
    limiter = Limiter(broken, nothing_spent, replicas=2, outage_grace_s=0.3)
    team = replace(TEAM, requests_per_minute=4)
    grants = [await limiter.admit(team, demand()) for _ in range(2)]
    assert not grants[0].reserved
    assert (await refusal(limiter, team, demand())).status == 429
    await limiter.settle(Settlement(grants[0], 1, 30, "[]"))
    await asyncio.sleep(0.35)
    assert (await refusal(limiter, team, demand())).status == 503

    healthy = Limiter(redis, nothing_spent)
    limiter._redis = redis  # pyright: ignore[reportPrivateUsage]
    limiter._admit, limiter._settle = healthy._admit, healthy._settle  # pyright: ignore[reportPrivateUsage]
    await asyncio.sleep(1.05)
    assert (await limiter.admit(team, demand())).reserved
    await limiter.flush()
    assert (await budget(redis))[0] == 30
    await broken.aclose()


@hypothesis_settings(
    max_examples=60,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(data=st.data())
async def test_budget_invariant(redis: Redis, data: st.DataObject) -> None:
    """Whatever the order of events, spent + reserved never exceeds the budget."""
    team = replace(TEAM, id=uuid4().hex, monthly_budget_nano=100)
    limiter = Limiter(redis, nothing_spent)
    active: list[Grant] = []
    done: list[Settlement] = []
    paid = 0
    for _ in range(data.draw(st.integers(1, 25))):
        action = data.draw(st.sampled_from(["admit", "admit", "settle", "repeat"]))
        if action == "admit":
            try:
                active.append(await limiter.admit(team, demand(cost=data.draw(st.integers(0, 60)))))
            except GatewayError:
                continue
        elif action == "settle" and active:
            grant = active.pop(data.draw(st.integers(0, len(active) - 1)))
            cost = data.draw(st.integers(0, grant.demand.worst_case_nano))
            done.append(Settlement(grant, 1, cost, "[]"))
            await limiter.settle(done[-1])
            paid += cost
        elif action == "repeat" and done:
            await limiter.settle(data.draw(st.sampled_from(done)))
        if active or done:
            spent, reserved = await budget(redis, team)
            assert spent == paid
            assert reserved == sum(g.demand.worst_case_nano for g in active)
            assert spent + reserved <= 100
