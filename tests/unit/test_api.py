from pathlib import Path

from fastapi.testclient import TestClient

from gateway.catalog import load_catalog
from gateway.main import create_app

CATALOG = load_catalog(Path(__file__).parents[2] / "catalog.yaml")


def test_models_lists_routes_before_pinned_models() -> None:
    with TestClient(create_app(CATALOG)) as client:
        body = client.get("/v1/models").json()
    assert [m["id"] for m in body["data"]] == ["smart", "fake/primary", "fake/backup"]
    assert [m["owned_by"] for m in body["data"]] == ["gateway", "fake", "fake"]
