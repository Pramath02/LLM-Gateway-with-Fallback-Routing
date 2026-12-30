"""Anthropic Messages."""

import json
from collections.abc import AsyncGenerator

import httpx2 as httpx

from gateway.domain.chat import (
    AssistantMessage,
    ChatRequest,
    Event,
    Finish,
    FinishReason,
    JsonSchemaFormat,
    NamedToolChoice,
    SystemMessage,
    TextDelta,
    ToolCallDelta,
    ToolMessage,
    Usage,
    UserContent,
    text_of,
)
from gateway.domain.errors import Failure, ProviderError
from gateway.providers.base import (
    Json,
    UpstreamCall,
    child,
    error_details,
    incomplete_stream,
    iter_sse,
    open_stream,
    parse_object,
    status_failure,
    tuning_params_set,
)

_SUPPORTED = {"temperature", "top_p", "parallel_tool_calls"}

_FINISH = {
    "end_turn": FinishReason.STOP,
    "stop_sequence": FinishReason.STOP,
    "max_tokens": FinishReason.LENGTH,
    "model_context_window_exceeded": FinishReason.LENGTH,
    "tool_use": FinishReason.TOOL_CALLS,
    "refusal": FinishReason.CONTENT_FILTER,
}


def classify(status: int, body: Json) -> Failure:
    # Context and billing problems share a generic 400, so only the message tells.
    message = str(error_details(body).get("message", "")).lower()
    if status == 400 and "prompt is too long" in message:
        return Failure.CONTEXT_LENGTH
    if status == 400 and "credit balance" in message:
        return Failure.QUOTA
    return status_failure(status)


def _image(url: str) -> Json:
    if url.startswith("data:"):
        media_type, _, data = url.removeprefix("data:").partition(";base64,")
        return {"type": "base64", "media_type": media_type, "data": data}
    return {"type": "url", "url": url}


def _user_blocks(content: UserContent) -> list[Json]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [
        {"type": "text", "text": part.text}
        if part.type == "text"
        else {"type": "image", "source": _image(part.image_url.url)}
        for part in content
    ]


def _tool_input(arguments: str) -> object:
    try:
        return json.loads(arguments or "{}")
    except ValueError as exc:
        message = "tool call arguments in the conversation are not valid JSON"
        raise ProviderError(Failure.INVALID_REQUEST, message) from exc


def _messages(request: ChatRequest) -> list[Json]:
    """Convert messages, merging neighbours that share a role.

    Parallel tool results are separate messages for OpenAI. Anthropic requires them
    together in the one user message that follows the tool calls.
    """
    merged: list[Json] = []
    for message in request.messages:
        if isinstance(message, SystemMessage):
            continue
        blocks: list[Json]
        if isinstance(message, ToolMessage):
            role = "user"
            blocks = [
                {
                    "type": "tool_result",
                    "tool_use_id": message.tool_call_id,
                    "content": text_of(message.content),
                }
            ]
        elif isinstance(message, AssistantMessage):
            role = "assistant"
            text = text_of(message.content) or message.refusal
            blocks = [{"type": "text", "text": text}] if text else []
            blocks += [
                {
                    "type": "tool_use",
                    "id": call.id,
                    "name": call.function.name,
                    "input": _tool_input(call.function.arguments),
                }
                for call in message.tool_calls or []
            ]
        else:
            role, blocks = "user", _user_blocks(message.content)
        if not blocks:
            continue
        if merged and merged[-1]["role"] == role:
            merged[-1]["content"] += blocks
        else:
            merged.append({"role": role, "content": blocks})
    return merged


def _tool_choice(request: ChatRequest) -> Json | None:
    choice: Json | None
    match request.tool_choice:
        case NamedToolChoice() as named:
            choice = {"type": "tool", "name": named.function.name}
        case "required":
            choice = {"type": "any"}
        case "none":
            return {"type": "none"}
        case "auto":
            choice = {"type": "auto"}
        case None:
            choice = None
    if request.parallel_tool_calls is False:
        choice = {**(choice or {"type": "auto"}), "disable_parallel_tool_use": True}
    return choice


def build_body(call: UpstreamCall) -> Json:
    request = call.request
    body: Json = {
        **call.defaults,
        "model": call.model,
        "max_tokens": call.max_tokens,
        "messages": _messages(request),
        "stream": True,
    }
    system = [text_of(m.content) for m in request.messages if isinstance(m, SystemMessage)]
    if system:
        body["system"] = "\n\n".join(system)
    if request.temperature is not None:
        body["temperature"] = request.temperature
    if request.top_p is not None:
        body["top_p"] = request.top_p
    if request.stop:
        body["stop_sequences"] = [request.stop] if isinstance(request.stop, str) else request.stop
    if request.tools:
        body["tools"] = [
            {
                "name": tool.function.name,
                "description": tool.function.description or "",
                "input_schema": tool.function.parameters or {"type": "object", "properties": {}},
                **({"strict": True} if tool.function.strict else {}),
            }
            for tool in request.tools
        ]
        if choice := _tool_choice(request):
            body["tool_choice"] = choice
    if isinstance(request.response_format, JsonSchemaFormat):
        schema = request.response_format.json_schema.schema_
        body["output_config"] = {
            **body.get("output_config", {}),
            "format": {"type": "json_schema", "schema": schema},
        }
    return body


class AnthropicAdapter:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    def unsupported(self, request: ChatRequest) -> set[str]:
        names = tuning_params_set(request) - _SUPPORTED
        if request.temperature is not None:
            if request.temperature > 1:  # the scale ends at 1 here, not 2
                names.add("temperature")
            elif request.top_p is not None:  # only one of the two is accepted
                names.add("top_p")
        return names

    async def stream(self, call: UpstreamCall) -> AsyncGenerator[Event]:
        usage: Json = {}
        tool_index = -1  # blocks also include text and thinking, so count tools separately
        finish: FinishReason | None = None
        async with open_stream(self._client, "v1/messages", build_body(call), classify) as response:
            async for data in iter_sse(response):
                event = parse_object(data)
                match event.get("type"):
                    case "message_start":
                        usage.update(child(child(event, "message"), "usage"))
                        yield _usage(usage)
                    case "content_block_start" if event["content_block"]["type"] == "tool_use":
                        tool_index += 1
                        block = event["content_block"]
                        yield ToolCallDelta(tool_index, id=block["id"], name=block["name"])
                    case "content_block_delta":
                        delta = event["delta"]
                        if delta["type"] == "text_delta" and delta["text"]:
                            yield TextDelta(delta["text"])
                        elif delta["type"] == "input_json_delta" and delta["partial_json"]:
                            yield ToolCallDelta(tool_index, arguments=delta["partial_json"])
                    case "message_delta":
                        usage.update(
                            {k: v for k, v in child(event, "usage").items() if v is not None}
                        )
                        if reason := event["delta"].get("stop_reason"):
                            finish = _FINISH.get(reason, FinishReason.STOP)
                    case "error":
                        # Reported inside a 200 response, so the status code said nothing.
                        error = error_details(event)
                        overloaded = error.get("type") == "overloaded_error"
                        raise ProviderError(
                            Failure.OVERLOADED if overloaded else Failure.UNAVAILABLE,
                            str(error.get("message"))[:500],
                        )
                    case "message_stop":
                        break
                    case _:
                        pass  # pings, and event types added later
        if finish is None:
            raise incomplete_stream()
        yield Finish(finish)
        yield _usage(usage)


def _usage(raw: Json) -> Usage:
    # input_tokens already excludes cached tokens, unlike OpenAI's count.
    return Usage(
        input=raw.get("input_tokens") or 0,
        cache_read=raw.get("cache_read_input_tokens") or 0,
        cache_write=raw.get("cache_creation_input_tokens") or 0,
        output=raw.get("output_tokens") or 0,
    )
