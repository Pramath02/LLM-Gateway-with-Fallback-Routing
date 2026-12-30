"""POST /v1/chat/completions."""

import asyncio
import json
import logging
import time
from collections.abc import AsyncGenerator
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from gateway.api.dependencies import PrincipalDep, ServicesDep
from gateway.api.streaming import ClientGone, EventStream, while_connected
from gateway.domain.chat import (
    ChatRequest,
    Event,
    Finish,
    RefusalDelta,
    TextDelta,
    ToolCallDelta,
    Usage,
)
from gateway.domain.errors import GatewayError, ProviderError
from gateway.service import Conversation, new_request_id

log = logging.getLogger(__name__)
router = APIRouter(prefix="/v1", tags=["chat"])

type Json = dict[str, Any]

# The body is read by hand to limit its size, so describe it for the API reference.
_EXAMPLE = {"model": "smart", "messages": [{"role": "user", "content": "Hello!"}]}
_BODY = {
    "requestBody": {
        "required": True,
        "content": {"application/json": {"schema": {"type": "object", "example": _EXAMPLE}}},
    }
}


@router.post("/chat/completions", openapi_extra=_BODY)
async def create_chat_completion(
    request: Request, principal: PrincipalDep, services: ServicesDep
) -> Response:
    """Answer a chat request, in OpenAI's format, from the first provider able to."""
    received = asyncio.get_running_loop().time()
    request.state.request_id = request_id = new_request_id()
    chat = _parse(await _read_body(request, services.max_body_bytes))

    conversation = await services.chat.begin(principal, chat, request_id, received)
    outcome = "error"
    try:
        # Headers wait for the first content, so a failure up to then can still be hidden.
        await while_connected(request.receive, conversation.execution.open())
        if chat.stream:
            include_usage = bool(chat.stream_options and chat.stream_options.include_usage)
            stream = _Stream(conversation, include_usage)
            outcome = "streaming"
            return EventStream(stream.chunks(), _headers(conversation), stream.close)
        completion = await _completion(conversation)
        outcome = "ok"
        return JSONResponse(completion, headers=_headers(conversation))
    except ClientGone:
        outcome = "client_gone"
        return Response(status_code=499)
    except GatewayError as exc:
        outcome = "invalid" if exc.status < 500 else "error"
        raise
    finally:
        if outcome != "streaming":
            conversation.close(outcome)


async def _read_body(request: Request, limit: int) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise GatewayError(413, "request_too_large", f"The body exceeds {limit} bytes.")
    return bytes(body)


def _parse(body: bytes) -> ChatRequest:
    try:
        return ChatRequest.model_validate_json(body)
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(map(str, first["loc"])) or "body"
        raise GatewayError(400, "invalid_request", f"{where}: {first['msg']}") from exc


def _headers(conversation: Conversation) -> dict[str, str]:
    execution, grant = conversation.execution, conversation.grant
    headers = {
        "x-gateway-request-id": conversation.request_id,
        "x-gateway-served-by": execution.current.candidate.id,
        "x-gateway-attempts": str(len(execution.attempts)),
    }
    if grant.reserved:
        headers |= {
            "x-ratelimit-limit-requests": str(grant.team.requests_per_minute),
            "x-ratelimit-limit-tokens": str(grant.team.tokens_per_minute),
            "x-ratelimit-remaining-requests": str(grant.requests_left),
            "x-ratelimit-remaining-tokens": str(max(0, grant.tokens_left)),
        }
    if dropped := execution.current.dropped:
        headers["x-gateway-dropped-params"] = ",".join(sorted(dropped))
    return headers


def _usage(usage: Usage) -> Json:
    return {
        "prompt_tokens": usage.prompt,
        "completion_tokens": usage.output,
        "total_tokens": usage.total,
        "prompt_tokens_details": {"cached_tokens": usage.cache_read},
    }


def _envelope(conversation: Conversation, kind: str) -> Json:
    return {
        "id": f"chatcmpl-{conversation.request_id}",
        "object": kind,
        "created": int(time.time()),
        "model": conversation.execution.current.candidate.id,
    }


async def _completion(conversation: Conversation) -> Json:
    text: list[str] = []
    refusal: list[str] = []
    calls: dict[int, Json] = {}
    finish = "stop"
    async for event in conversation.execution.events():
        match event:
            case TextDelta():
                text.append(event.text)
            case RefusalDelta():
                refusal.append(event.text)
            case ToolCallDelta():
                call = calls.setdefault(
                    event.index,
                    {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                )
                call["id"] = event.id or call["id"]
                call["function"]["name"] = event.name or call["function"]["name"]
                call["function"]["arguments"] += event.arguments
            case Finish():
                finish = event.reason.value
            case Usage():
                pass  # read from the attempt below
    message: Json = {
        "role": "assistant",
        "content": "".join(text) or None,
        "refusal": "".join(refusal) or None,
    }
    if calls:
        message["tool_calls"] = [calls[index] for index in sorted(calls)]
    usage, _ = conversation.usage_of(conversation.execution.current)
    return {
        **_envelope(conversation, "chat.completion"),
        "choices": [{"index": 0, "message": message, "finish_reason": finish, "logprobs": None}],
        "usage": _usage(usage),
    }


def _delta(event: Event) -> Json:
    match event:
        case TextDelta():
            return {"content": event.text}
        case RefusalDelta():
            return {"refusal": event.text}
        case ToolCallDelta():
            call: Json = {"index": event.index, "function": {"arguments": event.arguments}}
            if event.id:
                call |= {"id": event.id, "type": "function"}
            if event.name:
                call["function"]["name"] = event.name
            return {"tool_calls": [call]}
        case _:
            return {}


class _Stream:
    """Renders a committed answer as OpenAI stream chunks."""

    def __init__(self, conversation: Conversation, include_usage: bool) -> None:
        self._conversation = conversation
        self._include_usage = include_usage
        self._failed = False

    async def chunks(self) -> AsyncGenerator[bytes]:
        envelope = _envelope(self._conversation, "chat.completion.chunk")

        def chunk(delta: Json, finish: str | None = None) -> bytes:
            choice = {"index": 0, "delta": delta, "finish_reason": finish, "logprobs": None}
            return _sse({**envelope, "choices": [choice]})

        yield chunk({"role": "assistant", "content": ""})
        try:
            async for event in self._conversation.execution.events():
                if isinstance(event, Finish):
                    yield chunk({}, event.reason.value)
                elif not isinstance(event, Usage):
                    yield chunk(_delta(event))
        except ProviderError as exc:
            # Too late to switch provider. Report it and leave out [DONE], so the client
            # cannot mistake what it has for the whole answer.
            self._failed = True
            log.warning("stream %s broke off: %s", self._conversation.request_id, exc.failure)
            message = "The provider stopped before the answer was complete."
            error = GatewayError(502, "stream_interrupted", message, "server_error")
            yield _sse(error.body())
            return
        if self._include_usage:
            usage, _ = self._conversation.usage_of(self._conversation.execution.current)
            yield _sse({**envelope, "choices": [], "usage": _usage(usage)})
        yield b"data: [DONE]\n\n"

    def close(self, completed: bool) -> None:
        if self._failed:
            self._conversation.close("interrupted")
        else:
            self._conversation.close("ok" if completed else "client_gone")


def _sse(data: Json) -> bytes:
    return b"data: " + json.dumps(data, separators=(",", ":")).encode() + b"\n\n"
