"""Fixtures backed by real Redis and Postgres, kept apart from development data.

Start both with `docker compose up -d --wait redis postgres`.
"""

import os
import socket
from collections.abc import AsyncIterator

import asyncpg
import pytest
from pydantic import SecretStr
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import create_async_engine

from gateway.config import Settings
from gateway.ledger.repository import Repository
from gateway.ledger.tables import metadata

REDIS_URL = "redis://localhost:6379/15"
POSTGRES = "gateway:gateway@localhost:5432"


@pytest.fixture(scope="session", autouse=True)
def require_stores() -> None:
    for port in (6379, 5432):
        try:
            socket.create_connection(("localhost", port), timeout=1).close()
        except OSError:
            if os.environ.get("CI"):
                raise
            pytest.skip("needs Redis and Postgres")


@pytest.fixture
def settings() -> Settings:
    return Settings(
        redis_url=REDIS_URL,
        database_url=f"postgresql+asyncpg://{POSTGRES}/gateway_test",
        admin_token=SecretStr("admin"),
    )


@pytest.fixture
async def redis() -> AsyncIterator[Redis]:
    client = Redis.from_url(REDIS_URL)  # pyright: ignore[reportUnknownMemberType]
    await client.flushdb()
    yield client
    await client.aclose()


@pytest.fixture
async def repository(settings: Settings) -> AsyncIterator[Repository]:
    admin = await asyncpg.connect(f"postgresql://{POSTGRES}/gateway")
    if not await admin.fetchval("SELECT 1 FROM pg_database WHERE datname = 'gateway_test'"):
        await admin.execute("CREATE DATABASE gateway_test")
    await admin.close()
    engine = create_async_engine(settings.database_url)
    async with engine.begin() as db:
        await db.run_sync(metadata.drop_all)
        await db.run_sync(metadata.create_all)
    yield Repository(engine)
    await engine.dispose()
