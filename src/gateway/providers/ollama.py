"""Ollama's native chat API, which unlike its OpenAI-compatible one can set the context size."""

import json
from collections.abc import AsyncGenerator
from uuid import uuid4

import httpx2 as httpx

from gateway.domain.chat import (
    AssistantMessage,
    ChatRequest,
    Event,
    Finish,
    FinishReason,
    JsonObjectFormat,
    JsonSchemaFormat,
    TextDelta,
    ToolCallDelta,
    ToolMessage,
    Usage,
    UserMessage,
    text_of,
)
from gateway.domain.errors import Failure, ProviderError
from gateway.providers.base import (
    Json,
    UpstreamCall,
    child,
    children,
    error_details,
    incomplete_stream,
    iter_lines,
    open_stream,
    parse_object,
    status_failure,
    tuning_params_set,
)

_OPTIONS = ("temperature", "top_p", "presence_penalty", "frequency_penalty", "seed")


def _user(message: UserMessage) -> Json:
    if isinstance(message.content, str):
        return {"role": "user", "content": message.content}
    images: list[str] = []
    text = ""
    for part in message.content:
        if part.type == "text":
            text += part.text
            continue
        _, marker, data = part.image_url.url.partition(";base64,")
        if not marker:
            raise ProviderError(Failure.UNSUPPORTED, "Ollama accepts only inline images")
        images.append(data)
    return {"role": "user", "content": text, **({"images": images} if images else {})}


def _messages(request: ChatRequest) -> list[Json]:
    messages: list[Json] = []
    tool_names: dict[str, str] = {}  # results are matched to calls by name, not ID
    for message in request.messages:
        if isinstance(message, UserMessage):
            messages.append(_user(message))
        elif isinstance(message, ToolMessage):
            name = tool_names.get(message.tool_call_id, "")
            messages.append(
                {"role": "tool", "content": text_of(message.content), "tool_name": name}
            )
        elif isinstance(message, AssistantMessage):
            calls: list[Json] = []
            for call in message.tool_calls or []:
                tool_names[call.id] = call.function.name
                try:
                    arguments = json.loads(call.function.arguments or "{}")
                except ValueError as exc:
                    text = "tool call arguments in the conversation are not valid JSON"
                    raise ProviderError(Failure.INVALID_REQUEST, text) from exc
                calls.append({"function": {"name": call.function.name, "arguments": arguments}})
            entry: Json = {"role": "assistant", "content": text_of(message.content)}
            messages.append({**entry, "tool_calls": calls} if calls else entry)
        else:
            messages.append({"role": "system", "content": text_of(message.content)})
    return messages


def build_body(call: UpstreamCall) -> Json:
    request = call.request
    options: Json = {
        # Without this, Ollama silently cuts prompts down to its own default.
        "num_ctx": call.context_window,
        "num_predict": call.max_tokens,
    }
    for name in _OPTIONS:
        if (value := getattr(request, name)) is not None:
            options[name] = value
    if request.stop:
        options["stop"] = [request.stop] if isinstance(request.stop, str) else request.stop
    body: Json = {
        **call.defaults,
        "model": call.model,
        "messages": _messages(request),
        "options": options,
        "stream": True,
    }
    if request.tools and request.tool_choice != "none":
        body["tools"] = [
            tool.model_dump(exclude_none=True, exclude={"function": {"strict"}})
            for tool in request.tools
        ]
    if isinstance(request.response_format, JsonSchemaFormat):
        body["format"] = request.response_format.json_schema.schema_
    elif isinstance(request.response_format, JsonObjectFormat):
        body["format"] = "json"
    return body


class OllamaAdapter:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    def unsupported(self, request: ChatRequest) -> set[str]:
        return tuning_params_set(request) - set(_OPTIONS)

    async def stream(self, call: UpstreamCall) -> AsyncGenerator[Event]:
        tool_calls = 0

        def classify(status: int, _: Json) -> Failure:
            return status_failure(status)

        async with open_stream(self._client, "api/chat", build_body(call), classify) as response:
            async for line in iter_lines(response):
                if not line:
                    continue
                chunk = parse_object(line)
                if chunk.get("error"):
                    message = str(error_details(chunk).get("message"))[:500]
                    raise ProviderError(Failure.UNAVAILABLE, message)
                message = child(chunk, "message")
                if text := message.get("content"):
                    yield TextDelta(text)
                for tool in children(message, "tool_calls"):
                    function = tool["function"]
                    yield ToolCallDelta(
                        index=tool_calls,
                        id=f"call_{uuid4().hex}",
                        name=function["name"],
                        arguments=json.dumps(function.get("arguments") or {}),
                    )
                    tool_calls += 1
                if chunk.get("done"):
                    if tool_calls:
                        yield Finish(FinishReason.TOOL_CALLS)
                    elif chunk.get("done_reason") == "length":
                        yield Finish(FinishReason.LENGTH)
                    else:
                        yield Finish(FinishReason.STOP)
                    yield Usage(
                        input=chunk.get("prompt_eval_count") or 0,
                        output=chunk.get("eval_count") or 0,
                    )
                    return
        raise incomplete_stream()
