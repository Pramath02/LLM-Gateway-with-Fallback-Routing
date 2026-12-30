"""What every adapter shares: the interface, HTTP error handling and stream framing."""

import json
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Protocol, cast

import httpx2 as httpx

from gateway.domain.chat import ChatRequest, Event
from gateway.domain.errors import Failure, ProviderError

type Json = dict[str, Any]
type Classifier = Callable[[int, Json], Failure]


@dataclass(frozen=True, slots=True)
class UpstreamCall:
    """One attempt against one model. `request` holds only supported parameters."""

    model: str
    request: ChatRequest
    max_tokens: int
    context_window: int
    defaults: Mapping[str, Any]


class ProviderAdapter(Protocol):
    """Translates and classifies errors. Never retries, routes or counts anything."""

    def unsupported(self, request: ChatRequest) -> set[str]:
        """Name the tuning parameters set on `request` that this format cannot express."""
        ...

    def stream(self, call: UpstreamCall) -> AsyncGenerator[Event]:
        """Yield events ending with Finish and Usage, or raise ProviderError."""
        ...


def parse_object(data: str | bytes) -> Json:
    try:
        value: object = json.loads(data)
    except ValueError as exc:
        raise ProviderError(Failure.UNAVAILABLE, "provider sent malformed JSON") from exc
    if not isinstance(value, dict):
        raise ProviderError(Failure.UNAVAILABLE, "provider sent unexpected JSON")
    return cast(Json, value)


def child(data: Json, key: str) -> Json:
    """Return a nested object, or an empty one if it is missing or null."""
    value = data.get(key)
    return cast(Json, value) if isinstance(value, dict) else {}


def children(data: Json, key: str) -> list[Json]:
    """Return a nested list of objects, or an empty one if it is missing or null."""
    value = data.get(key)
    return cast(list[Json], value) if isinstance(value, list) else []


def error_details(body: Json) -> Json:
    """Return the `error` object, or an empty one if the body has another shape."""
    error = body.get("error")
    if isinstance(error, str):
        return {"message": error}
    return cast(Json, error) if isinstance(error, dict) else {}


def status_failure(status: int) -> Failure:
    """Classify a status code alone. Vendors refine this using the error body."""
    if status in {401, 403, 404}:
        return Failure.MISCONFIGURED
    if status == 402:
        return Failure.QUOTA
    if status == 429:
        return Failure.RATE_LIMITED
    if status in {503, 529}:
        return Failure.OVERLOADED
    if status in {408, 409} or status >= 500:
        return Failure.UNAVAILABLE
    return Failure.INVALID_REQUEST


def _retry_after(headers: httpx.Headers) -> float | None:
    try:
        return max(0.0, float(headers["retry-after"]))
    except (KeyError, ValueError):  # absent, or the rarely used date form
        return None


@asynccontextmanager
async def open_stream(
    client: httpx.AsyncClient, path: str, body: Json, classify: Classifier
) -> AsyncGenerator[httpx.Response]:
    """POST and yield a successful response, turning every failure into ProviderError."""
    try:
        async with client.stream("POST", path, json=body) as response:
            if not response.is_success:
                try:
                    payload = parse_object(await response.aread())
                except ProviderError:
                    payload = {}
                message = str(error_details(payload).get("message") or "no details given")
                raise ProviderError(
                    classify(response.status_code, payload),
                    message[:500],
                    status=response.status_code,
                    retry_after_s=_retry_after(response.headers),
                )
            yield response
    except httpx.PoolTimeout as exc:
        raise ProviderError(Failure.SATURATED, "no free connection to provider") from exc
    except httpx.ConnectTimeout as exc:
        raise ProviderError(Failure.UNAVAILABLE, "ConnectTimeout") from exc
    except httpx.TimeoutException as exc:
        raise ProviderError(Failure.TIMEOUT, type(exc).__name__) from exc
    except httpx.TransportError as exc:
        raise ProviderError(Failure.UNAVAILABLE, type(exc).__name__) from exc


async def iter_lines(response: httpx.Response) -> AsyncIterator[bytes]:
    """Split on newlines only.

    The client's own line iterator also splits on characters such as U+2028, which
    may legally appear inside a JSON string.
    """
    buffer = bytearray()
    async for data in response.aiter_bytes():
        buffer += data
        if b"\n" not in data:
            continue
        *lines, rest = buffer.split(b"\n")
        buffer = bytearray(rest)
        for line in lines:
            yield bytes(line).removesuffix(b"\r")
    if buffer:
        yield bytes(buffer)


async def iter_sse(response: httpx.Response) -> AsyncIterator[bytes]:
    """Yield the data of each server-sent event."""
    data: list[bytes] = []
    async for line in iter_lines(response):
        if line.startswith(b"data:"):
            data.append(line[5:].removeprefix(b" "))
        elif not line and data:
            yield b"\n".join(data)
            data.clear()
    if data:
        yield b"\n".join(data)


def incomplete_stream() -> ProviderError:
    return ProviderError(Failure.UNAVAILABLE, "stream ended before the answer was complete")


TUNING_PARAMS = frozenset(
    {
        "temperature",
        "top_p",
        "presence_penalty",
        "frequency_penalty",
        "seed",
        "reasoning_effort",
        "user",
        "parallel_tool_calls",
    }
)


def tuning_params_set(request: ChatRequest) -> set[str]:
    return {name for name in TUNING_PARAMS if getattr(request, name) is not None}
