"""Builds one adapter, with its own connection pool, for each provider in the catalog."""

import os
from collections.abc import AsyncGenerator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager

import httpx2 as httpx

from gateway.catalog import Provider, ProviderKind
from gateway.providers.anthropic import AnthropicAdapter
from gateway.providers.base import ProviderAdapter
from gateway.providers.ollama import OllamaAdapter
from gateway.providers.openai import OpenAIAdapter

_ANTHROPIC_VERSION = "2023-06-01"

# Reads have no limit here. The router times first tokens and gaps itself.
_TIMEOUT = httpx.Timeout(None, connect=2.0, write=10.0, pool=1.0)
_LIMITS = httpx.Limits(max_connections=4000, max_keepalive_connections=200, keepalive_expiry=30)


def _headers(provider: Provider) -> dict[str, str]:
    key = os.environ.get(provider.api_key_env, "") if provider.api_key_env else ""
    match provider.kind:
        case ProviderKind.ANTHROPIC:
            return {"anthropic-version": _ANTHROPIC_VERSION, **({"x-api-key": key} if key else {})}
        case ProviderKind.OPENAI | ProviderKind.OLLAMA:
            return {"authorization": f"Bearer {key}"} if key else {}


def missing_keys(providers: Mapping[str, Provider]) -> list[str]:
    """Name the environment variables the catalog needs but the environment lacks."""
    names = {p.api_key_env for p in providers.values() if p.api_key_env}
    return sorted(name for name in names if not os.environ.get(name))


@asynccontextmanager
async def open_adapters(
    providers: Mapping[str, Provider], base_urls: Mapping[str, str]
) -> AsyncGenerator[dict[str, ProviderAdapter]]:
    """Yield adapters by provider name. `base_urls` overrides the catalog's addresses."""
    adapters: dict[str, ProviderAdapter] = {}
    async with AsyncExitStack() as stack:
        for name, provider in providers.items():
            client = await stack.enter_async_context(
                httpx.AsyncClient(
                    base_url=base_urls.get(name, provider.base_url).rstrip("/") + "/",
                    headers=_headers(provider),
                    timeout=_TIMEOUT,
                    limits=_LIMITS,
                )
            )
            match provider.kind:
                case ProviderKind.OPENAI:
                    adapters[name] = OpenAIAdapter(client)
                case ProviderKind.ANTHROPIC:
                    adapters[name] = AnthropicAdapter(client)
                case ProviderKind.OLLAMA:
                    adapters[name] = OllamaAdapter(client)
        yield adapters
