"""Every database query the gateway makes."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine

from gateway.domain.team import Team
from gateway.ledger.tables import api_keys, teams, usage_events

_TEAM = (
    teams.c.id,
    teams.c.name,
    teams.c.requests_per_minute,
    teams.c.tokens_per_minute,
    teams.c.monthly_budget_nano,
    teams.c.allowed_routes,
)


def _team(row: Any) -> Team:
    return Team(
        id=row.id,
        name=row.name,
        requests_per_minute=row.requests_per_minute,
        tokens_per_minute=row.tokens_per_minute,
        monthly_budget_nano=row.monthly_budget_nano,
        allowed_routes=frozenset(row.allowed_routes),
    )


@dataclass(frozen=True, slots=True)
class KeyRecord:
    id: str
    secret_hash: bytes
    expires_at: datetime | None
    team: Team


@dataclass(frozen=True, slots=True)
class ModelUsage:
    model: str
    requests: int
    input_tokens: int
    output_tokens: int
    cost_nano: int


class Repository:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def find_key(self, key_id: str) -> KeyRecord | None:
        """Return a key that has not been revoked, with its team."""
        query = (
            select(api_keys.c.secret_hash, api_keys.c.expires_at, *_TEAM)
            .join_from(api_keys, teams)
            .where(api_keys.c.id == key_id, api_keys.c.revoked_at.is_(None))
        )
        async with self._engine.connect() as db:
            row = (await db.execute(query)).one_or_none()
        return KeyRecord(key_id, row.secret_hash, row.expires_at, _team(row)) if row else None

    async def create_team(self, team: Team) -> bool:
        """Return False if the name is taken."""
        values = {
            "id": team.id,
            "name": team.name,
            "requests_per_minute": team.requests_per_minute,
            "tokens_per_minute": team.tokens_per_minute,
            "monthly_budget_nano": team.monthly_budget_nano,
            "allowed_routes": sorted(team.allowed_routes),
        }
        statement = insert(teams).values(values).on_conflict_do_nothing().returning(teams.c.id)
        async with self._engine.begin() as db:
            return (await db.execute(statement)).first() is not None

    async def list_teams(self) -> list[Team]:
        async with self._engine.connect() as db:
            return [_team(row) for row in await db.execute(select(*_TEAM).order_by(teams.c.name))]

    async def update_team(self, team_id: str, changes: dict[str, Any]) -> Team | None:
        statement = update(teams).where(teams.c.id == team_id).values(changes).returning(*_TEAM)
        async with self._engine.begin() as db:
            row = (await db.execute(statement)).one_or_none()
        return _team(row) if row else None

    async def create_key(
        self, key_id: str, team_id: str, name: str, secret_hash: bytes, expires_at: datetime | None
    ) -> bool:
        """Return False if the team does not exist."""
        source = select(teams.c.id).where(teams.c.id == team_id)
        async with self._engine.begin() as db:
            if (await db.execute(source)).first() is None:
                return False
            await db.execute(
                insert(api_keys).values(
                    id=key_id,
                    team_id=team_id,
                    name=name,
                    secret_hash=secret_hash,
                    expires_at=expires_at,
                )
            )
        return True

    async def revoke_key(self, key_id: str) -> bool:
        statement = (
            update(api_keys)
            .where(api_keys.c.id == key_id, api_keys.c.revoked_at.is_(None))
            .values(revoked_at=datetime.now(UTC))
            .returning(api_keys.c.id)
        )
        async with self._engine.begin() as db:
            return (await db.execute(statement)).first() is not None

    async def save_usage(self, rows: Sequence[dict[str, Any]]) -> None:
        """Insert usage rows, ignoring any already saved."""
        if rows:
            async with self._engine.begin() as db:
                await db.execute(insert(usage_events).on_conflict_do_nothing(), rows)

    async def spent_nano(self, team_id: str, period: str) -> int:
        query = select(func.coalesce(func.sum(usage_events.c.cost_nano), 0)).where(
            usage_events.c.team_id == team_id, usage_events.c.period == period
        )
        async with self._engine.connect() as db:
            return int((await db.execute(query)).scalar_one())

    async def usage_by_model(self, team_id: str, period: str) -> list[ModelUsage]:
        events = usage_events.c
        prompt = events.input_tokens + events.cache_read_tokens + events.cache_write_tokens
        query = (
            select(
                events.model,
                func.count(events.request_id.distinct()).label("requests"),
                func.sum(prompt).label("input_tokens"),
                func.sum(events.output_tokens).label("output_tokens"),
                func.sum(events.cost_nano).label("cost_nano"),
            )
            .where(events.team_id == team_id, events.period == period)
            .group_by(events.model)
            .order_by(events.model)
        )
        async with self._engine.connect() as db:
            return [
                ModelUsage(
                    row.model,
                    int(row.requests),
                    int(row.input_tokens),
                    int(row.output_tokens),
                    int(row.cost_nano),
                )
                for row in await db.execute(query)
            ]
