from pathlib import Path

from fastapi.testclient import TestClient

from gateway.catalog import load_catalog
from gateway.main import create_app

CATALOG = load_catalog(Path(__file__).parents[2] / "catalog.yaml")


def test_alive_and_ready_while_running() -> None:
    with TestClient(create_app(CATALOG)) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/readyz").status_code == 200


def test_alive_but_not_ready_before_startup() -> None:
    client = TestClient(create_app(CATALOG))  # without "with", startup does not run
    assert client.get("/healthz").status_code == 200
    assert client.get("/readyz").status_code == 503
