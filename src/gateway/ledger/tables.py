"""Database schema. Migrations in `migrations/` create it."""

from datetime import datetime

from sqlalchemy import (
    ARRAY,
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    String,
    Table,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB

metadata = MetaData(
    naming_convention={
        "ix": "ix_%(table_name)s_%(column_0_name)s",
        "uq": "uq_%(table_name)s_%(column_0_name)s",
        "fk": "fk_%(table_name)s_%(column_0_name)s",
        "pk": "pk_%(table_name)s",
    }
)


def _created() -> Column[datetime]:
    return Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now())


teams = Table(
    "teams",
    metadata,
    Column("id", String(32), primary_key=True),
    Column("name", String(100), nullable=False, unique=True),
    Column("requests_per_minute", Integer, nullable=False),
    Column("tokens_per_minute", Integer, nullable=False),
    Column("monthly_budget_nano", BigInteger, nullable=False),
    Column("allowed_routes", ARRAY(String), nullable=False),  # pyright: ignore[reportUnknownArgumentType]
    _created(),
)

api_keys = Table(
    "api_keys",
    metadata,
    Column("id", String(32), primary_key=True),
    Column("team_id", String(32), ForeignKey("teams.id"), nullable=False, index=True),
    Column("name", String(100), nullable=False),
    Column("secret_hash", LargeBinary(32), nullable=False),
    _created(),
    Column("expires_at", DateTime(timezone=True)),
    Column("revoked_at", DateTime(timezone=True)),
)

# Append-only, one row per attempt. Budgets can be rebuilt from it.
usage_events = Table(
    "usage_events",
    metadata,
    Column("request_id", String(32), primary_key=True),
    Column("attempt", Integer, primary_key=True),
    Column("team_id", String(32), nullable=False),
    Column("key_id", String(32), nullable=False),
    Column("period", String(7), nullable=False),
    Column("route", String(200), nullable=False),
    Column("model", String(200), nullable=False),
    Column("result", String(32), nullable=False),
    Column("input_tokens", Integer, nullable=False),
    Column("cache_read_tokens", Integer, nullable=False),
    Column("cache_write_tokens", Integer, nullable=False),
    Column("output_tokens", Integer, nullable=False),
    Column("cost_nano", BigInteger, nullable=False),
    Column("prices", JSONB, nullable=False),
    Column("estimated", Boolean, nullable=False),
    Column("first_token_s", Float),
    Column("duration_s", Float, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Index("ix_usage_events_team_period", "team_id", "period"),
)
