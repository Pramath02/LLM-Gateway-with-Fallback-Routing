"""Settings read from GATEWAY_* environment variables or a .env file."""

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GATEWAY_", env_file=".env", extra="ignore")

    host: str = "127.0.0.1"
    port: int = 8080
    catalog_path: Path = Path("catalog.yaml")
    otlp_endpoint: str | None = None
    """Base URL of an OTLP/HTTP trace collector. Tracing is not exported when unset."""
