"""OpenAI-compatible model listing."""

from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel

from gateway.api.dependencies import PrincipalDep, ServicesDep

router = APIRouter(prefix="/v1", tags=["models"])


class Model(BaseModel):
    id: str
    object: Literal["model"] = "model"
    created: int = 0
    owned_by: str


class ModelList(BaseModel):
    object: Literal["list"] = "list"
    data: list[Model]


@router.get("/models")
async def list_models(principal: PrincipalDep, services: ServicesDep) -> ModelList:
    """List what this key may use: routes, which can fall back, then single models."""
    catalog = services.chat.catalog
    routes = [Model(id=name, owned_by="gateway") for name in catalog.routes]
    pinned = [Model(id=name, owned_by=name.split("/", 1)[0]) for name in catalog.models]
    return ModelList(data=[m for m in routes + pinned if principal.team.may_use(m.id)])
