from pathlib import Path

from fastapi.testclient import TestClient
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from gateway.catalog import load_catalog
from gateway.main import create_app

CATALOG = load_catalog(Path(__file__).parents[2] / "catalog.yaml")


def test_models_lists_routes_before_pinned_models() -> None:
    with TestClient(create_app(CATALOG)) as client:
        body = client.get("/v1/models").json()
    assert [m["id"] for m in body["data"]] == [
        "smart",
        "local",
        "fake-openai/primary",
        "fake-anthropic/backup",
        "fake-ollama/local",
    ]
    assert body["data"][0]["owned_by"] == "gateway"
    assert body["data"][2]["owned_by"] == "fake-openai"


def test_metrics_are_exposed() -> None:
    with TestClient(create_app(CATALOG)) as client:
        response = client.get("/metrics")
    assert response.status_code == 200
    assert "python_info" in response.text


def test_requests_are_traced_but_health_checks_are_not() -> None:
    spans = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(spans))
    with TestClient(create_app(CATALOG, provider)) as client:
        client.get("/healthz")
        client.get("/v1/models")
        names = [span.name for span in spans.get_finished_spans()]
    assert names == ["GET /v1/models"]
