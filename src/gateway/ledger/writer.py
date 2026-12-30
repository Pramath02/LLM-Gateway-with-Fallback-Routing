"""Moves usage events from the Redis stream into Postgres.

Delivery is at least once. A row's key is its request and attempt, so saving an event
twice changes nothing.
"""

import asyncio
import json
import logging
import time
from datetime import datetime
from typing import Any, cast

from redis.asyncio import Redis
from redis.exceptions import RedisError, ResponseError
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from gateway.ledger.repository import Repository
from gateway.limits.limiter import USAGE_STREAM, budget_key, current_period
from gateway.telemetry import metrics

log = logging.getLogger(__name__)

_GROUP = "ledger"
_DEAD_LETTERS = "usage:dead"
_BATCH = 500
_CLAIM_AFTER_MS = 60_000
_RECONCILE_EVERY_S = 60.0

type Entry = tuple[bytes, dict[bytes, bytes]]


def _rows(entry: Entry) -> list[dict[str, Any]]:
    rows = cast(list[dict[str, Any]], json.loads(entry[1][b"event"]))
    for row in rows:
        row["created_at"] = datetime.fromisoformat(row["created_at"])
    return rows


class LedgerWriter:
    """`redis` must allow blocking reads, so it needs a longer timeout than the limiter's."""

    def __init__(self, redis: Redis, repository: Repository, consumer: str) -> None:
        self._redis = redis
        self._repository = repository
        self._consumer = consumer
        self._next_reconcile = 0.0

    async def run(self) -> None:
        """Run until cancelled, riding out outages of either store."""
        ready = False
        while True:
            try:
                if not ready:
                    await self.prepare()
                    ready = True
                await self.step(block_ms=1000)
                await self._housekeeping()
            except (RedisError, SQLAlchemyError, OSError) as exc:
                log.warning("ledger writer is waiting: %s", exc)
                ready = False  # Redis may have come back empty
                await asyncio.sleep(1)

    async def prepare(self) -> None:
        try:
            await self._redis.xgroup_create(USAGE_STREAM, _GROUP, id="0", mkstream=True)
        except ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    async def step(self, block_ms: int | None = None) -> int:
        """Save one batch. Return how many events were handled."""
        entries = await self._abandoned() or await self._new(block_ms)
        if not entries:
            return 0
        try:
            await self._repository.save_usage([row for e in entries for row in _rows(e)])
        except (DBAPIError, ValueError, KeyError) as exc:
            if isinstance(exc, DBAPIError) and exc.connection_invalidated:
                raise
            await self._save_one_by_one(entries)
        ids = [entry[0] for entry in entries]
        async with self._redis.pipeline() as pipe:
            pipe.xack(USAGE_STREAM, _GROUP, *ids)
            pipe.xdel(USAGE_STREAM, *ids)
            await pipe.execute()
        return len(entries)

    async def _new(self, block_ms: int | None) -> list[Entry]:
        reply = await self._redis.xreadgroup(
            _GROUP, self._consumer, {USAGE_STREAM: ">"}, count=_BATCH, block=block_ms
        )
        if not reply:
            return []
        streams = cast(Any, reply)
        batches: Any = streams.values() if hasattr(streams, "values") else [s[1] for s in streams]
        return [entry for batch in batches for entry in _flatten(batch)]

    async def _abandoned(self) -> list[Entry]:
        """Take over events that a crashed replica read but never saved."""
        reply = await self._redis.xautoclaim(
            USAGE_STREAM, _GROUP, self._consumer, min_idle_time=_CLAIM_AFTER_MS, count=_BATCH
        )
        return [e for e in cast(list[Entry], cast(Any, reply)[1]) if e[1]]

    async def _save_one_by_one(self, entries: list[Entry]) -> None:
        """Isolate events the database refuses, so one cannot block all the others."""
        for entry in entries:
            try:
                await self._repository.save_usage(_rows(entry))
            except (DBAPIError, ValueError, KeyError) as exc:
                if isinstance(exc, DBAPIError) and exc.connection_invalidated:
                    raise
                log.exception("usage event %s was set aside", entry[0])
                await self._redis.xadd(_DEAD_LETTERS, cast(Any, entry[1]))

    async def _housekeeping(self) -> None:
        oldest = cast(list[Entry], await self._redis.xrange(USAGE_STREAM, count=1))
        lag = time.time() - int(oldest[0][0].split(b"-")[0]) / 1000 if oldest else 0.0
        metrics.LEDGER_LAG.set(max(0.0, lag))
        if not oldest and time.monotonic() >= self._next_reconcile:
            self._next_reconcile = time.monotonic() + _RECONCILE_EVERY_S
            await self.reconcile()

    async def reconcile(self) -> dict[str, int]:
        """Compare budget counters with the ledger. Return each team's difference."""
        period = current_period()
        drift: dict[str, int] = {}
        for team in await self._repository.list_teams():
            counter = await cast(Any, self._redis.hget(budget_key(team.id, period), "spent"))
            if counter is None:
                continue
            drift[team.name] = int(counter) - await self._repository.spent_nano(team.id, period)
            metrics.LEDGER_DRIFT.labels(team.name).set(drift[team.name] / 1e9)
        return drift


def _flatten(batch: Any) -> list[Entry]:
    """Accept both shapes redis-py returns: a list of entries, or a list of such lists."""
    if batch and isinstance(batch[0], list):
        return [entry for part in batch for entry in part]
    return list(batch)
