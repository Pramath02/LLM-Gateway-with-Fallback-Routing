from decimal import Decimal
from pathlib import Path

import pytest

from gateway.catalog import CatalogError, ProviderKind, load_catalog

ROOT = Path(__file__).parents[2]

VALID = """
providers:
  fake: { kind: openai, base_url: http://localhost }
models:
  fake/a:
    context_window: 1000
    max_output: 100
    price_per_mtok: { input: "0.15", cache_read: "0", cache_write: "0", output: "0.60" }
routes:
  smart:
    default_max_tokens: 50
    targets: [fake/a]
"""


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "catalog.yaml"
    path.write_text(text)
    return path


def test_shipped_catalog_is_valid() -> None:
    catalog = load_catalog(ROOT / "catalog.yaml")
    assert [t.model for t in catalog.routes["smart"].targets] == [
        "fake-openai/primary",
        "fake-anthropic/backup",
        "fake-ollama/local",
    ]


def test_live_catalog_is_valid() -> None:
    catalog = load_catalog(ROOT / "catalog.live.yaml")
    assert {provider.kind for provider in catalog.providers.values()} == set(ProviderKind)


def test_prices_are_exact(tmp_path: Path) -> None:
    catalog = load_catalog(write(tmp_path, VALID))
    assert catalog.models["fake/a"].price_per_mtok.input == Decimal("0.15")


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("targets: [fake/a]", "targets: [fake/typo]", "unknown model 'fake/typo'"),
        ("targets: [fake/a]", "targets: [fake/a, fake/a]", "more than once"),
        ("  fake: {", "  other: {", "unknown provider 'fake'"),
        ("targets: [fake/a]", "targets: []", "at least 1 item"),
        ("default_max_tokens: 50", "default_max_tokens: 500", "allows 100"),
        ("default_max_tokens: 50", "deadlin_s: 50", "deadlin_s"),
        ("max_output: 100", "max_output: 5000", "cannot exceed context_window"),
        ('input: "0.15"', "input: 0.15", "prices must be quoted"),
        ('input: "0.15"', 'input: "-1"', "greater than or equal to 0"),
        ("  smart:", "  fake/smart:", "marks a pinned model"),
    ],
)
def test_mistakes_are_explained(tmp_path: Path, old: str, new: str, message: str) -> None:
    with pytest.raises(CatalogError, match=message):
        load_catalog(write(tmp_path, VALID.replace(old, new)))


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(CatalogError, match="cannot read"):
        load_catalog(tmp_path / "nope.yaml")


def test_malformed_yaml(tmp_path: Path) -> None:
    with pytest.raises(CatalogError, match="not valid YAML"):
        load_catalog(write(tmp_path, "models: ["))
