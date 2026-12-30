"""OpenAI Chat Completions."""

from collections.abc import AsyncGenerator

import httpx2 as httpx

from gateway.domain.chat import (
    ChatRequest,
    Event,
    Finish,
    FinishReason,
    RefusalDelta,
    TextDelta,
    ToolCallDelta,
    Usage,
)
from gateway.domain.errors import Failure, ProviderError
from gateway.providers.base import (
    Json,
    UpstreamCall,
    child,
    children,
    error_details,
    incomplete_stream,
    iter_sse,
    open_stream,
    parse_object,
    status_failure,
)


def classify(status: int, body: Json) -> Failure:
    error = error_details(body)
    code = error.get("code")
    if code == "context_length_exceeded":
        return Failure.CONTEXT_LENGTH
    if "insufficient_quota" in (code, error.get("type")):
        return Failure.QUOTA
    return status_failure(status)


def _usage(raw: Json) -> Usage:
    # prompt_tokens includes cached tokens, so subtract them.
    details = child(raw, "prompt_tokens_details")
    read = details.get("cached_tokens") or 0
    write = details.get("cache_write_tokens") or 0
    return Usage(
        input=max(0, raw["prompt_tokens"] - read - write),
        cache_read=read,
        cache_write=write,
        output=raw["completion_tokens"],
    )


def _finish_reason(raw: str) -> FinishReason:
    try:
        return FinishReason(raw)
    except ValueError:
        return FinishReason.STOP


class OpenAIAdapter:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    def unsupported(self, request: ChatRequest) -> set[str]:
        return set()

    async def stream(self, call: UpstreamCall) -> AsyncGenerator[Event]:
        body = {
            **call.defaults,
            **call.request.model_dump(
                mode="json",
                by_alias=True,
                exclude_none=True,
                exclude={"max_tokens", "stream_options"},
            ),
            "model": call.model,
            "max_completion_tokens": call.max_tokens,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        finished = False
        async with open_stream(self._client, "chat/completions", body, classify) as response:
            async for data in iter_sse(response):
                if data == b"[DONE]":
                    break
                chunk = parse_object(data)
                if chunk.get("error"):
                    error = error_details(chunk)
                    raise ProviderError(Failure.UNAVAILABLE, str(error.get("message"))[:500])
                for choice in children(chunk, "choices"):
                    delta = child(choice, "delta")
                    if text := delta.get("content"):
                        yield TextDelta(text)
                    if refusal := delta.get("refusal"):
                        yield RefusalDelta(refusal)
                    for tool in children(delta, "tool_calls"):
                        function = child(tool, "function")
                        yield ToolCallDelta(
                            index=tool["index"],
                            id=tool.get("id"),
                            name=function.get("name"),
                            arguments=function.get("arguments") or "",
                        )
                    if reason := choice.get("finish_reason"):
                        finished = True
                        yield Finish(_finish_reason(reason))
                if raw := child(chunk, "usage"):
                    yield _usage(raw)
        if not finished:
            raise incomplete_stream()
