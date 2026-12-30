"""Chooses which targets could serve a request, before spending anything on it."""

from dataclasses import dataclass

from gateway.catalog import Capability, Catalog, ModelSpec, Route, Target
from gateway.domain.chat import (
    ChatRequest,
    JsonObjectFormat,
    JsonSchemaFormat,
    NamedToolChoice,
)
from gateway.domain.errors import GatewayError
from gateway.routing.estimate import TokenEstimator, text_bytes


@dataclass(frozen=True, slots=True)
class Candidate:
    """A target that can serve this request."""

    target: Target
    spec: ModelSpec
    input_tokens: int
    max_tokens: int

    @property
    def id(self) -> str:
        return self.target.model

    @property
    def provider(self) -> str:
        return self.id.split("/", 1)[0]

    @property
    def model(self) -> str:
        return self.id.split("/", 1)[1]


@dataclass(frozen=True, slots=True)
class Plan:
    route: str
    deadline_s: float
    candidates: tuple[Candidate, ...]
    text_bytes: int


def _needs(request: ChatRequest) -> set[Capability]:
    needs: set[Capability] = set()
    if request.tools and request.tool_choice != "none":
        needs.add(Capability.TOOLS)
        if request.tool_choice == "required" or isinstance(request.tool_choice, NamedToolChoice):
            needs.add(Capability.FORCED_TOOL_CHOICE)
    if request.has_images:
        needs.add(Capability.VISION)
    if isinstance(request.response_format, JsonObjectFormat):
        needs.add(Capability.JSON_OBJECT)
    if isinstance(request.response_format, JsonSchemaFormat):
        needs.add(Capability.JSON_SCHEMA)
    return needs


def find_route(catalog: Catalog, name: str) -> Route:
    """Resolve a route name, or a pinned `provider/model`, which never falls back."""
    if route := catalog.routes.get(name):
        return route
    if spec := catalog.models.get(name):
        # A pinned model keeps the timeouts it was given in a route.
        targets = (t for r in catalog.routes.values() for t in r.targets if t.model == name)
        target = next(targets, Target(model=name))
        return Route(targets=(target,), default_max_tokens=min(2048, spec.max_output))
    raise GatewayError(404, "model_not_found", f"The model '{name}' does not exist.")


def make_plan(catalog: Catalog, estimator: TokenEstimator, request: ChatRequest) -> Plan:
    route = find_route(catalog, request.model)
    wanted_output = request.output_limit or route.default_max_tokens
    needs = _needs(request)
    size = text_bytes(request)

    candidates: list[Candidate] = []
    missing: set[Capability] = set()
    for target in route.targets:
        spec = catalog.models[target.model]
        if lacking := needs - spec.capabilities:
            missing |= lacking
            continue
        max_tokens = min(wanted_output, spec.max_output)
        images = request.image_count * spec.image_tokens
        tokens = estimator.input_tokens(target.model, size, len(request.messages), images)
        if tokens + max_tokens <= spec.context_window:
            candidates.append(Candidate(target, spec, tokens, max_tokens))

    if candidates:
        return Plan(request.model, route.deadline_s, tuple(candidates), size)
    if all(needs - catalog.models[target.model].capabilities for target in route.targets):
        features = ", ".join(sorted(missing))
        raise GatewayError(
            400, "unsupported_feature", f"No model behind '{request.model}' supports: {features}."
        )
    raise GatewayError(
        400,
        "context_length_exceeded",
        f"The request is too long for every suitable model behind '{request.model}'.",
    )
