"""Management of teams and keys, and reporting on spending."""

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any
from uuid import uuid4

from fastapi import APIRouter, Depends, Query
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from gateway.api.dependencies import ServicesDep, require_admin
from gateway.auth import generate_key
from gateway.domain.errors import GatewayError
from gateway.domain.money import nano_to_usd, usd_to_nano
from gateway.domain.team import ALL_ROUTES, Team
from gateway.ledger.repository import ModelUsage
from gateway.limits.limiter import current_period

router = APIRouter(prefix="/admin/v1", tags=["admin"], dependencies=[Depends(require_admin)])

Limit = Annotated[int, Field(gt=0, le=2_000_000_000)]
Dollars = Annotated[Decimal, Field(gt=0, le=1_000_000)]
Name = Annotated[str, Field(min_length=1, max_length=100)]


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NewTeam(_Body):
    name: Name
    requests_per_minute: Limit = 60
    tokens_per_minute: Limit = 100_000
    monthly_budget_usd: Dollars
    allowed_routes: list[str] = [ALL_ROUTES]


class TeamChanges(_Body):
    requests_per_minute: Limit | None = None
    tokens_per_minute: Limit | None = None
    monthly_budget_usd: Dollars | None = None
    allowed_routes: list[str] | None = None


class TeamView(BaseModel):
    id: str
    name: str
    requests_per_minute: int
    tokens_per_minute: int
    monthly_budget_usd: Decimal
    allowed_routes: list[str]


class NewKey(_Body):
    team_id: str
    name: Name
    expires_at: AwareDatetime | None = None


class CreatedKey(BaseModel):
    id: str
    key: str
    """The full key. It is shown once and cannot be recovered."""
    expires_at: datetime | None


class ModelUsageView(BaseModel):
    model: str
    requests: int
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal


class UsageView(BaseModel):
    team_id: str
    period: str
    cost_usd: Decimal
    models: list[ModelUsageView]


def _view(team: Team) -> TeamView:
    return TeamView(
        id=team.id,
        name=team.name,
        requests_per_minute=team.requests_per_minute,
        tokens_per_minute=team.tokens_per_minute,
        monthly_budget_usd=nano_to_usd(team.monthly_budget_nano),
        allowed_routes=sorted(team.allowed_routes),
    )


def _not_found(what: str) -> GatewayError:
    return GatewayError(404, "not_found", f"There is no such {what}.")


def _check_routes(services: ServicesDep, names: list[str]) -> None:
    catalog = services.chat.catalog
    for name in names:
        if name != ALL_ROUTES and name not in catalog.routes and name not in catalog.models:
            raise GatewayError(400, "unknown_route", f"'{name}' is not in the catalog.")


@router.post("/teams", status_code=201)
async def create_team(body: NewTeam, services: ServicesDep) -> TeamView:
    _check_routes(services, body.allowed_routes)
    team = Team(
        id=uuid4().hex,
        name=body.name,
        requests_per_minute=body.requests_per_minute,
        tokens_per_minute=body.tokens_per_minute,
        monthly_budget_nano=usd_to_nano(body.monthly_budget_usd),
        allowed_routes=frozenset(body.allowed_routes),
    )
    if not await services.repository.create_team(team):
        raise GatewayError(409, "team_exists", f"There is already a team named '{body.name}'.")
    return _view(team)


@router.get("/teams")
async def list_teams(services: ServicesDep) -> list[TeamView]:
    return [_view(team) for team in await services.repository.list_teams()]


@router.patch("/teams/{team_id}")
async def update_team(team_id: str, body: TeamChanges, services: ServicesDep) -> TeamView:
    changes: dict[str, Any] = body.model_dump(exclude_none=True)
    if not changes:
        raise GatewayError(400, "invalid_request", "There is nothing to change.")
    if body.allowed_routes is not None:
        _check_routes(services, body.allowed_routes)
    if "monthly_budget_usd" in changes:
        changes["monthly_budget_nano"] = usd_to_nano(changes.pop("monthly_budget_usd"))
    team = await services.repository.update_team(team_id, changes)
    if team is None:
        raise _not_found("team")
    await services.authenticator.announce_change()
    return _view(team)


@router.post("/keys", status_code=201)
async def create_key(body: NewKey, services: ServicesDep) -> CreatedKey:
    key_id, key, digest = generate_key()
    if not await services.repository.create_key(
        key_id, body.team_id, body.name, digest, body.expires_at
    ):
        raise _not_found("team")
    return CreatedKey(id=key_id, key=key, expires_at=body.expires_at)


@router.delete("/keys/{key_id}", status_code=204)
async def revoke_key(key_id: str, services: ServicesDep) -> None:
    if not await services.repository.revoke_key(key_id):
        raise _not_found("active key")
    await services.authenticator.announce_change()


@router.get("/usage")
async def usage(
    services: ServicesDep,
    team_id: str,
    period: Annotated[str | None, Query(pattern=r"^\d{4}-\d{2}$")] = None,
) -> UsageView:
    """Report a team's spending in one month, which defaults to the current one (UTC)."""
    period = period or current_period()
    models = await services.repository.usage_by_model(team_id, period)
    return UsageView(
        team_id=team_id,
        period=period,
        cost_usd=nano_to_usd(sum(m.cost_nano for m in models)),
        models=[_model_view(m) for m in models],
    )


def _model_view(usage: ModelUsage) -> ModelUsageView:
    return ModelUsageView(
        model=usage.model,
        requests=usage.requests,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cost_usd=nano_to_usd(usage.cost_nano),
    )
