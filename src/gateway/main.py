"""Application factory and command-line entry point."""

import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI
from opentelemetry.sdk.trace import TracerProvider

from gateway.api import health, metrics, models
from gateway.catalog import Catalog, CatalogError, load_catalog
from gateway.config import Settings
from gateway.telemetry.tracing import build_tracer_provider, instrument


def create_app(catalog: Catalog, tracer_provider: TracerProvider | None = None) -> FastAPI:
    provider = tracer_provider or build_tracer_provider(None)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        app.state.ready = True
        try:
            yield
        finally:
            app.state.ready = False
            provider.shutdown()  # sends any spans still waiting to be exported

    app = FastAPI(title="LLM Gateway", lifespan=lifespan)
    app.state.catalog = catalog
    for router in (health.router, metrics.router, models.router):
        app.include_router(router)
    instrument(app, provider)
    return app


def run() -> None:
    settings = Settings()
    try:
        catalog = load_catalog(settings.catalog_path)
    except CatalogError as exc:
        sys.exit(f"Cannot start: {exc}")
    app = create_app(catalog, build_tracer_provider(settings.otlp_endpoint))
    uvicorn.run(app, host=settings.host, port=settings.port)
