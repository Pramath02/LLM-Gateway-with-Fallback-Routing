"""Admission and settlement: reserve the worst case, then replace it with the truth."""

import asyncio
import logging
import math
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from redis.asyncio import Redis
from redis.exceptions import RedisError

from gateway.domain.errors import GatewayError
from gateway.domain.team import Team
from gateway.telemetry import metrics

log = logging.getLogger(__name__)

USAGE_STREAM = "usage"
_LUA = Path(__file__).parent / "lua"
_BUDGET_TTL_S = 40 * 24 * 3600
_LEASE_MARGIN_S = 30.0
_PROBE_EVERY_S = 1.0
_MAX_PENDING = 10_000

type SpentLoader = Callable[[str, str], Awaitable[int]]


def current_period() -> str:
    return datetime.now(UTC).strftime("%Y-%m")


def budget_key(team_id: str, period: str) -> str:
    return f"budget:{team_id}:{period}"


@dataclass(frozen=True, slots=True)
class Demand:
    """What a request might consume."""

    request_id: str
    tokens: int
    worst_case_nano: int
    deadline_s: float
    targets: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Grant:
    team: Team
    demand: Demand
    period: str
    reserved: bool
    """False if admitted without Redis, so there is no reservation to release."""
    requests_left: int
    tokens_left: int
    cooling: set[str] = field(default_factory=set[str])


@dataclass(frozen=True, slots=True)
class Settlement:
    grant: Grant
    tokens: int
    cost_nano: int
    event: str


def _budget_unavailable() -> GatewayError:
    return GatewayError(
        503,
        "budget_unavailable",
        "Budgets cannot be checked right now. Try again shortly.",
        "server_error",
        {"retry-after": "5"},
    )


class _LocalBuckets:
    """Rate limiting for one replica, used while Redis is unreachable."""

    def __init__(self, replicas: int) -> None:
        self._replicas = replicas
        self._levels: dict[tuple[str, str], tuple[float, float]] = {}

    def take(self, team: Team, tokens: int) -> str | None:
        """Take from both buckets, or name the one that is short and take nothing."""
        now = time.monotonic()
        new: dict[tuple[str, str], tuple[float, float]] = {}
        for kind, limit, amount in (
            ("requests", team.requests_per_minute, 1),
            ("tokens", team.tokens_per_minute, tokens),
        ):
            capacity = max(amount, limit / self._replicas)
            level, at = self._levels.get((team.id, kind), (capacity, now))
            level = min(capacity, level + (now - at) * capacity / 60)
            if level < amount:
                return kind
            new[team.id, kind] = (level - amount, now)
        self._levels.update(new)
        return None


class Limiter:
    def __init__(
        self,
        redis: Redis,
        load_spent: SpentLoader,
        *,
        replicas: int = 1,
        outage_grace_s: float = 60.0,
    ) -> None:
        self._redis = redis
        self._load_spent = load_spent
        self._admit = redis.register_script((_LUA / "admit.lua").read_text())
        self._settle = redis.register_script((_LUA / "settle.lua").read_text())
        self._local = _LocalBuckets(replicas)
        self._outage_grace_s = outage_grace_s
        self._down_since: float | None = None
        self._next_probe = 0.0
        self._pending: deque[Settlement] = deque(maxlen=_MAX_PENDING)
        self._cooling: dict[str, float] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        metrics.STORE_UP.set(1)

    async def admit(self, team: Team, demand: Demand) -> Grant:
        """Reserve capacity and money for a request, or raise GatewayError."""
        if demand.tokens > team.tokens_per_minute:
            raise GatewayError(
                413,
                "request_too_large",
                f"The request needs about {demand.tokens} tokens, more than this team's "
                f"whole limit of {team.tokens_per_minute} per minute.",
            )
        if self._reachable():
            try:
                grant = await self._twice(lambda: self._admit_shared(team, demand))
            except (RedisError, OSError) as exc:
                self._mark_down(exc)
            else:
                self._mark_up()
                return grant
        return self._admit_locally(team, demand)

    async def settle(self, settlement: Settlement) -> None:
        """Record actual usage. Never raises: during an outage it is kept for later."""
        if self._reachable():
            try:
                await self._twice(lambda: self._settle_shared(settlement))
            except (RedisError, OSError) as exc:
                self._mark_down(exc)
            else:
                return
        if len(self._pending) == _MAX_PENDING:
            log.error("usage buffer is full; the oldest event is lost")
        self._pending.append(settlement)

    def cool_down(self, target: str, seconds: float) -> None:
        """Keep every replica away from a target whose quota is used up."""
        self._cooling[target] = time.monotonic() + seconds
        task = asyncio.create_task(self._share_cooldown(target, seconds))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def run(self) -> None:
        """Replay settlements held back by an outage. Runs until cancelled."""
        while True:
            await asyncio.sleep(_PROBE_EVERY_S)
            await self.flush()

    async def flush(self) -> None:
        while self._pending and self._reachable():
            try:
                await self._settle_shared(self._pending[0])
            except (RedisError, OSError) as exc:
                self._mark_down(exc)
                return
            self._mark_up()
            self._pending.popleft()

    async def _twice[T](self, call: Callable[[], Awaitable[T]]) -> T:
        """Forgive one failure. An outage suspends budgets, so be sure there is one.

        Both scripts can be repeated safely if only the reply was lost.
        """
        try:
            return await call()
        except (RedisError, OSError):
            if self._down_since is not None:
                raise
            return await call()

    async def _admit_shared(self, team: Team, demand: Demand) -> Grant:
        period = current_period()
        budget = budget_key(team.id, period)
        keys = [
            f"requests:{team.id}",
            f"tokens:{team.id}",
            budget,
            f"reservations:{team.id}:{period}",
            *(f"cooldown:{target}" for target in demand.targets),
        ]
        args = [
            team.requests_per_minute,
            team.tokens_per_minute,
            demand.tokens,
            team.monthly_budget_nano,
            demand.worst_case_nano,
            demand.request_id,
            int((demand.deadline_s + _LEASE_MARGIN_S) * 1000),
        ]
        reply = cast(list[Any], await self._admit(keys, args))
        if reply[0] == b"cold":
            # First request of the month, or Redis lost its data.
            spent = await self._spent_from_ledger(team, period)
            await self._redis.hsetnx(budget, "spent", str(spent))
            await self._redis.expire(budget, _BUDGET_TTL_S)
            reply = cast(list[Any], await self._admit(keys, args))

        verdict = cast(bytes, reply[0]).decode()
        wait_ms, requests_left, tokens_left, expired = (int(n) for n in reply[1:5])
        if expired:
            metrics.EXPIRED.inc(expired)
        if verdict != "ok":
            raise self._refusal(team, verdict, wait_ms / 1000)
        flags = zip(demand.targets, reply[5:], strict=True)
        cooling = {target for target, flag in flags if flag} | self._cooling_locally()
        return Grant(team, demand, period, True, requests_left, tokens_left, cooling)

    async def _spent_from_ledger(self, team: Team, period: str) -> int:
        try:
            return await self._load_spent(team.id, period)
        except Exception as exc:
            log.exception("could not load a budget from the ledger")
            raise _budget_unavailable() from exc

    def _admit_locally(self, team: Team, demand: Demand) -> Grant:
        down_for = time.monotonic() - (self._down_since or time.monotonic())
        if down_for > self._outage_grace_s:
            raise _budget_unavailable()
        if short := self._local.take(team, demand.tokens):
            raise self._refusal(team, short, 1.0)
        return Grant(team, demand, current_period(), False, 0, 0, self._cooling_locally())

    def _refusal(self, team: Team, limit: str, wait_s: float) -> GatewayError:
        metrics.REJECTIONS.labels(team.name, limit).inc()
        if limit == "budget":
            return GatewayError(
                402,
                "budget_exhausted",
                "This request could exceed what is left of the team's monthly budget.",
                "insufficient_quota",
            )
        if limit == "reserved":
            return GatewayError(
                429,
                "budget_reserved",
                "Requests in progress hold the rest of the team's monthly budget.",
                "rate_limit_error",
                {"retry-after": str(math.ceil(wait_s))},
            )
        return GatewayError(
            429,
            "rate_limit_exceeded",
            f"The team's limit on {limit} per minute was reached.",
            "rate_limit_error",
            {"retry-after": str(max(1, math.ceil(wait_s)))},
        )

    async def _settle_shared(self, settlement: Settlement) -> None:
        grant = settlement.grant
        team, demand = grant.team, grant.demand
        reserved_tokens = demand.tokens if grant.reserved else 0
        spent = await self._settle(
            [
                f"settled:{demand.request_id}",
                f"tokens:{team.id}",
                budget_key(team.id, grant.period),
                f"reservations:{team.id}:{grant.period}",
                USAGE_STREAM,
            ],
            [
                demand.request_id,
                demand.worst_case_nano,
                settlement.cost_nano,
                reserved_tokens - settlement.tokens,
                team.tokens_per_minute,
                settlement.event,
            ],
        )
        if int(cast(int, spent)) > 0:
            ratio = int(cast(int, spent)) / team.monthly_budget_nano
            metrics.BUDGET_USED.labels(team.name).set(ratio)

    async def _share_cooldown(self, target: str, seconds: float) -> None:
        try:
            await self._redis.set(f"cooldown:{target}", "1", px=max(1, int(seconds * 1000)))
        except (RedisError, OSError) as exc:
            log.warning("could not share a cooldown: %s", exc)

    def _cooling_locally(self) -> set[str]:
        now = time.monotonic()
        return {target for target, until in self._cooling.items() if until > now}

    def _reachable(self) -> bool:
        """During an outage, let one caller per second find out whether it is over."""
        if self._down_since is None:
            return True
        now = time.monotonic()
        if now < self._next_probe:
            return False
        self._next_probe = now + _PROBE_EVERY_S
        return True

    def _mark_down(self, exc: Exception) -> None:
        now = time.monotonic()
        self._next_probe = now + _PROBE_EVERY_S
        if self._down_since is None:
            self._down_since = now
            metrics.STORE_UP.set(0)
            log.error("Redis is unavailable, limiting locally: %s", exc)

    def _mark_up(self) -> None:
        if self._down_since is not None:
            self._down_since = None
            metrics.STORE_UP.set(1)
            log.warning("Redis is back")
