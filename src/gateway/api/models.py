"""OpenAI-compatible model listing."""

from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel

from gateway.catalog import Catalog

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
async def list_models(request: Request) -> ModelList:
    """List routes, which can fall back, followed by pinned models, which cannot."""
    catalog: Catalog = request.app.state.catalog
    routes = [Model(id=name, owned_by="gateway") for name in catalog.routes]
    pinned = [Model(id=name, owned_by=name.split("/", 1)[0]) for name in catalog.models]
    return ModelList(data=routes + pinned)
