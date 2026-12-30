"""Command-line entry point that brings the database schema up to date."""

from pathlib import Path

from alembic import command
from alembic.config import Config

from gateway.config import Settings


def run() -> None:
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).parent / "migrations"))
    config.attributes["url"] = Settings().database_url
    command.upgrade(config, "head")
