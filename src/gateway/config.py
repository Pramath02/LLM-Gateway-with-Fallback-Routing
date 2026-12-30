"""Settings read from GATEWAY_* environment variables or a .env file."""

from pathlib import Path

from pydantic import Field, PositiveInt, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GATEWAY_", env_file=".env", extra="ignore")

    host: str = "127.0.0.1"
    port: int = 8080
    catalog_path: Path = Path("catalog.yaml")
    redis_url: str = "redis://localhost:6379/0"
    database_url: str = "postgresql+asyncpg://gateway:gateway@localhost:5432/gateway"

    admin_token: SecretStr | None = None
    """Credential for /admin. Those endpoints do not exist when it is unset."""

    provider_base_urls: dict[str, str] = Field(default_factory=dict[str, str])
    """Replaces provider addresses from the catalog, as JSON: {"openai": "http://..."}."""

    replicas: PositiveInt = 1
    """How many gateways share the load. Splits rate limits while Redis is down."""

    max_body_bytes: PositiveInt = 20_000_000
    drain_delay_s: float = 0.0
    """How long to report not-ready before refusing connections, so balancers notice."""

    otlp_endpoint: str | None = None
    """Base URL of an OTLP/HTTP trace collector. Traces are not exported when unset."""
