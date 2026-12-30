"""Application factory and command-line entry point."""

import asyncio
import logging
import resource
import signal
import socket
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from types import FrameType
from uuid import uuid4

import uvicorn
from fastapi import FastAPI
from opentelemetry.sdk.trace import TracerProvider
from sqlalchemy.ext.asyncio import create_async_engine

from gateway.api import admin, chat, errors, health, metrics, models
from gateway.api.dependencies import Services
from gateway.auth import Authenticator
from gateway.catalog import Catalog, CatalogError, load_catalog
from gateway.config import Settings
from gateway.ledger.repository import Repository
from gateway.ledger.writer import LedgerWriter
from gateway.limits.limiter import Limiter
from gateway.providers.registry import missing_keys, open_adapters
from gateway.redis import connect
from gateway.routing.breaker import CircuitBreaker, State
from gateway.routing.executor import Executor
from gateway.service import ChatService
from gateway.telemetry.metrics import BREAKER
from gateway.telemetry.tracing import build_tracer_provider, instrument

log = logging.getLogger(__name__)

_WANTED_FILES = 16_384


def _breakers(catalog: Catalog) -> dict[str, CircuitBreaker]:
    def build(model_id: str) -> CircuitBreaker:
        gauge = BREAKER.labels(*model_id.split("/", 1))
        gauge.set(State.CLOSED)
        return CircuitBreaker(on_change=gauge.set)

    return {model_id: build(model_id) for model_id in catalog.models}


@asynccontextmanager
async def _services(
    catalog: Catalog, settings: Settings, provider: TracerProvider
) -> AsyncGenerator[Services]:
    """Build everything a replica needs, and shut it down in the right order."""
    tracer = provider.get_tracer("gateway")
    # Patient, because a false alarm suspends budget checks.
    redis = connect(settings.redis_url, timeout_s=1.0)
    slow_redis = connect(
        settings.redis_url, timeout_s=15, connections=8
    )  # for reads that wait on purpose
    engine = create_async_engine(settings.database_url, pool_pre_ping=True, pool_size=10)
    repository = Repository(engine)
    authenticator = Authenticator(repository, slow_redis)
    limiter = Limiter(redis, repository.spent_nano, replicas=settings.replicas)
    writer = LedgerWriter(slow_redis, repository, f"{socket.gethostname()}-{uuid4().hex[:8]}")

    async with open_adapters(catalog.providers, settings.provider_base_urls) as adapters:
        executor = Executor(adapters, _breakers(catalog), tracer, limiter.cool_down)
        service = ChatService(catalog, limiter, executor, tracer)
        workers = [
            asyncio.create_task(run()) for run in (limiter.run, writer.run, authenticator.run)
        ]
        try:
            yield Services(
                chat=service,
                authenticator=authenticator,
                repository=repository,
                admin_token=settings.admin_token,
                max_body_bytes=settings.max_body_bytes,
            )
        finally:
            await service.drain()
            await limiter.flush()
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
    await redis.aclose()
    await slow_redis.aclose()
    await engine.dispose()


def create_app(
    catalog: Catalog, settings: Settings, tracer_provider: TracerProvider | None = None
) -> FastAPI:
    provider = tracer_provider or build_tracer_provider(settings.otlp_endpoint)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        async with _services(catalog, settings, provider) as services:
            app.state.services = services
            app.state.ready = True
            yield
            app.state.ready = False
        provider.shutdown()  # sends any spans still waiting to be exported

    app = FastAPI(title="LLM Gateway", lifespan=lifespan)
    for router in (chat.router, models.router, admin.router, health.router, metrics.router):
        app.include_router(router)
    errors.install(app)
    instrument(app, provider)
    return app


class _Server(uvicorn.Server):
    """Reports not-ready for a while before it stops accepting connections."""

    def __init__(self, config: uvicorn.Config, app: FastAPI, drain_delay_s: float) -> None:
        super().__init__(config)
        self._app = app
        self._drain_delay_s = drain_delay_s

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        if sig != signal.SIGTERM or not self._app.state.ready:
            super().handle_exit(sig, frame)
            return
        self._app.state.ready = False
        loop = asyncio.get_running_loop()
        loop.call_later(self._drain_delay_s, super().handle_exit, sig, frame)


def _allow_many_connections() -> None:
    """Raise the open file limit. A stream holds two files: its client and its provider."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    wanted = _WANTED_FILES if hard == resource.RLIM_INFINITY else min(_WANTED_FILES, hard)
    if soft < wanted:
        resource.setrlimit(resource.RLIMIT_NOFILE, (wanted, hard))
        soft = wanted
    if soft < _WANTED_FILES:
        log.warning("only %d open files allowed: about %d streams at once", soft, soft // 2)


def run() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx2").setLevel(logging.WARNING)  # it logs every request
    _allow_many_connections()
    settings = Settings()
    try:
        catalog = load_catalog(settings.catalog_path)
    except CatalogError as exc:
        sys.exit(f"Cannot start: {exc}")
    for name in missing_keys(catalog.providers):
        log.warning("%s is not set, so its provider will reject requests", name)
    app = create_app(catalog, settings)
    longest = max(route.deadline_s for route in catalog.routes.values())
    config = uvicorn.Config(
        app,
        host=settings.host,
        port=settings.port,
        access_log=False,  # metrics and traces say more, for less
        timeout_graceful_shutdown=int(longest) + 5,
    )
    _Server(config, app, settings.drain_delay_s).run()
