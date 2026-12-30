"""The migrations must build exactly the schema the code expects."""

import asyncio
from pathlib import Path
from typing import Any

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import create_async_engine

import gateway.ledger
from gateway.config import Settings
from gateway.ledger.repository import Repository
from gateway.ledger.tables import metadata


async def test_migrations_match_the_tables(settings: Settings, repository: Repository) -> None:
    engine = create_async_engine(settings.database_url)
    async with engine.begin() as db:
        await db.run_sync(metadata.drop_all)
        await db.execute(text("DROP TABLE IF EXISTS alembic_version"))

    config = Config()
    location = Path(gateway.ledger.__file__).parent / "migrations"
    config.set_main_option("script_location", str(location))
    config.attributes["url"] = settings.database_url
    await asyncio.to_thread(command.upgrade, config, "head")

    def differences(connection: Connection) -> Any:
        return compare_metadata(MigrationContext.configure(connection), metadata)

    async with engine.begin() as db:
        assert await db.run_sync(differences) == []
        await db.execute(text("DROP TABLE alembic_version"))
    await engine.dispose()
