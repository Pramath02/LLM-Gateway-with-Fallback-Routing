"""The catalog: which models exist, what they cost, and how routes fall back."""

from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Self

import yaml
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PositiveFloat,
    PositiveInt,
    ValidationError,
    model_validator,
)

from gateway.domain.money import Prices


class CatalogError(Exception):
    """The catalog file is missing or invalid."""


def _reject_float(value: object) -> object:
    # YAML reads 0.15 as a binary float, which cannot represent it exactly.
    if isinstance(value, float):
        raise ValueError(f'prices must be quoted, for example "{value}"')
    return value


Price = Annotated[Decimal, BeforeValidator(_reject_float), Field(ge=0, allow_inf_nan=False)]
ModelId = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]*/\S+$")]


class _Strict(BaseModel):
    """Rejects unknown fields, so a misspelled setting is an error rather than ignored."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class Capability(StrEnum):
    TOOLS = "tools"
    FORCED_TOOL_CHOICE = "forced_tool_choice"
    VISION = "vision"
    JSON_OBJECT = "json_object"
    JSON_SCHEMA = "json_schema"


class ProviderKind(StrEnum):
    """The wire format a provider speaks."""

    OPENAI = "openai"
    ANTHROPIC = "anthropic"
    OLLAMA = "ollama"


class Pricing(_Strict):
    """US dollars per million tokens."""

    input: Price
    cache_read: Price
    cache_write: Price
    output: Price

    @property
    def prices(self) -> Prices:
        return Prices(self.input, self.cache_read, self.cache_write, self.output)


class Provider(_Strict):
    kind: ProviderKind
    base_url: str
    api_key_env: str | None = None
    """Name of the environment variable holding the key. Never the key itself."""


class ModelSpec(_Strict):
    context_window: PositiveInt
    max_output: PositiveInt
    capabilities: frozenset[Capability] = frozenset()
    price_per_mtok: Pricing
    image_tokens: PositiveInt = 1600
    """Input tokens to assume for each image."""
    unsupported_params: frozenset[str] = frozenset()
    """Tuning parameters this model rejects. They are dropped and reported."""
    request_defaults: dict[str, Any] = {}
    """Fields added to the provider request unless the client set them."""

    @model_validator(mode="after")
    def _output_fits_context(self) -> Self:
        if self.max_output > self.context_window:
            raise ValueError("max_output cannot exceed context_window")
        return self


class Target(_Strict):
    """One step in a route's fallback chain."""

    model: ModelId
    first_token_timeout_s: PositiveFloat = 15.0
    idle_timeout_s: PositiveFloat = 20.0
    """Longest allowed gap between pieces of an answer."""

    @model_validator(mode="before")
    @classmethod
    def _accept_bare_model_id(cls, value: object) -> object:
        return {"model": value} if isinstance(value, str) else value


class Route(_Strict):
    deadline_s: PositiveFloat = 120.0
    default_max_tokens: PositiveInt = 2048
    targets: Annotated[tuple[Target, ...], Field(min_length=1)]


class Catalog(_Strict):
    providers: Annotated[dict[str, Provider], Field(min_length=1)]
    models: Annotated[dict[ModelId, ModelSpec], Field(min_length=1)]
    routes: Annotated[dict[str, Route], Field(min_length=1)]

    @model_validator(mode="after")
    def _routes_are_consistent(self) -> Self:
        for model in self.models:
            if (provider := model.split("/", 1)[0]) not in self.providers:
                raise ValueError(f"model '{model}' uses unknown provider '{provider}'")

        for name, route in self.routes.items():
            if "/" in name:
                raise ValueError(f"route '{name}' cannot contain '/', which marks a pinned model")

            seen: set[str] = set()
            for target in route.targets:
                spec = self.models.get(target.model)
                if spec is None:
                    raise ValueError(f"route '{name}' uses unknown model '{target.model}'")
                if target.model in seen:
                    raise ValueError(f"route '{name}' lists '{target.model}' more than once")
                if route.default_max_tokens > spec.max_output:
                    raise ValueError(
                        f"route '{name}' defaults to {route.default_max_tokens} output tokens, "
                        f"but '{target.model}' allows {spec.max_output}"
                    )
                seen.add(target.model)
        return self


def load_catalog(path: Path) -> Catalog:
    try:
        raw: object = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise CatalogError(f"cannot read {path}: {exc.strerror}") from exc
    except yaml.YAMLError as exc:
        raise CatalogError(f"{path} is not valid YAML: {exc}") from exc

    try:
        return Catalog.model_validate(raw)
    except ValidationError as exc:
        problems = "\n".join(
            f"  - {'.'.join(map(str, error['loc'])) or 'catalog'}: {error['msg']}"
            for error in exc.errors()
        )
        raise CatalogError(f"{path} is invalid:\n{problems}") from exc
