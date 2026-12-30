"""Application factory and command-line entry point."""

import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI

from gateway.api import health, models
from gateway.catalog import Catalog, CatalogError, load_catalog
from gateway.config import Settings


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncGenerator[None]:
    app.state.ready = True
    try:
        yield
    finally:
        app.state.ready = False


def create_app(catalog: Catalog) -> FastAPI:
    app = FastAPI(title="LLM Gateway", lifespan=_lifespan)
    app.state.catalog = catalog
    for router in (health.router, models.router):
        app.include_router(router)
    return app


def run() -> None:
    settings = Settings()
    try:
        catalog = load_catalog(settings.catalog_path)
    except CatalogError as exc:
        sys.exit(f"Cannot start: {exc}")
    uvicorn.run(create_app(catalog), host=settings.host, port=settings.port)
