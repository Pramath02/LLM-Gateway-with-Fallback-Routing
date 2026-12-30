"""Endpoints that work without Redis or Postgres."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import SecretStr

from gateway.catalog import load_catalog
from gateway.config import Settings
from gateway.main import create_app

CATALOG = load_catalog(Path(__file__).parents[2] / "catalog.yaml")
NOWHERE = Settings(
    redis_url="redis://127.0.0.1:1/0",
    database_url="postgresql+asyncpg://x:x@127.0.0.1:1/x",
    admin_token=None,
)


def test_alive_and_ready_while_running() -> None:
    with TestClient(create_app(CATALOG, NOWHERE)) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/readyz").status_code == 200


def test_alive_but_not_ready_before_startup() -> None:
    client = TestClient(create_app(CATALOG, NOWHERE))  # without "with", startup does not run
    assert client.get("/healthz").status_code == 200
    assert client.get("/readyz").status_code == 503


def test_metrics_are_exposed() -> None:
    with TestClient(create_app(CATALOG, NOWHERE)) as client:
        assert "gateway_breaker_state" in client.get("/metrics").text


def test_requests_are_traced_but_health_checks_are_not() -> None:
    spans = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(spans))
    with TestClient(create_app(CATALOG, NOWHERE, provider)) as client:
        client.get("/healthz")
        client.get("/v1/models")
        names = [span.name for span in spans.get_finished_spans()]
    assert names == ["GET /v1/models"]


@pytest.mark.parametrize("token", [None, "Bearer nope", "Bearer gw_x", "Bearer gw__", "Basic abc"])
def test_malformed_keys_are_refused_without_a_lookup(token: str | None) -> None:
    headers = {"authorization": token} if token else {}
    with TestClient(create_app(CATALOG, NOWHERE)) as client:
        response = client.get("/v1/models", headers=headers)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_api_key"


def test_admin_api_is_off_without_a_token() -> None:
    with TestClient(create_app(CATALOG, NOWHERE)) as client:
        assert client.get("/admin/v1/teams").status_code == 404


def test_admin_api_needs_the_right_token() -> None:
    settings = NOWHERE.model_copy(update={"admin_token": SecretStr("right")})
    with TestClient(create_app(CATALOG, settings)) as client:
        response = client.get("/admin/v1/teams", headers={"authorization": "Bearer wrong"})
    assert response.status_code == 401
