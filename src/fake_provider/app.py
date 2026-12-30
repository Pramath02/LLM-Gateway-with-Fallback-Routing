"""Simulated OpenAI, Anthropic and Ollama chat APIs.

Each model name has its own mode, set with `PUT /control/{model}`:

    {"mode": "server_error"}              fail every request
    {"mode": "ok", "error_rate": 0.3}     fail some requests
    {"mode": "ok", "chunk_delay_s": 0.2}  answer slowly
"""

import asyncio
import json
import random
from collections import Counter
from collections.abc import AsyncIterator, Callable
from typing import Any, Literal

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel

type Json = dict[str, Any]

Mode = Literal[
    "ok",
    "server_error",
    "overloaded",
    "rate_limited",
    "quota",
    "bad_credentials",
    "invalid_request",
    "context_length",
    "stall",  # accept the request, then send nothing
    "error_in_stream",  # report an error inside a 200 response, before any content
    "die_mid_stream",  # drop the connection halfway through the answer
    "stall_mid_stream",
    "refuse",
]


class Behaviour(BaseModel):
    mode: Mode = "ok"
    error_rate: float = 0.0
    chunk_delay_s: float = 0.0
    first_token_delay_s: float = 0.0
    words: int = 12


def _words(behaviour: Behaviour, model: str) -> list[str]:
    text = f"Hello from {model}. This is a simulated answer, sent one word at a time 🙂".split()
    return [f"{text[i % len(text)]} " for i in range(behaviour.words)]


def _input_tokens(body: Json) -> int:
    return max(1, len(json.dumps(body.get("messages", ""))) // 4)


def _wanted_tool(body: Json) -> str | None:
    """Call the first tool, unless its result is already in the conversation."""
    tools = body.get("tools")
    if not tools or "tool_result" in json.dumps(body["messages"]):
        return None
    if any(message.get("role") == "tool" for message in body["messages"]):
        return None
    tool = tools[0]
    return tool.get("name") or tool["function"]["name"]


# Fragments as a real provider sends them: split mid-token, valid only once joined.
_ARGUMENTS = ['{"ci', 'ty": "Pa', 'ris"}']


def _sse(data: Json, event: str | None = None) -> bytes:
    prefix = f"event: {event}\n" if event else ""
    return f"{prefix}data: {json.dumps(data, ensure_ascii=False)}\n\n".encode()


async def _openai(body: Json, behaviour: Behaviour) -> AsyncIterator[bytes]:
    def chunk(delta: Json, finish: str | None = None) -> bytes:
        choice = {"index": 0, "delta": delta, "finish_reason": finish}
        return _sse({"id": "x", "object": "chat.completion.chunk", "choices": [choice]})

    yield chunk({"role": "assistant", "content": ""})
    if behaviour.mode == "error_in_stream":
        yield _sse({"error": {"message": "simulated", "type": "server_error", "code": None}})
        return
    output = 0
    finish = "stop"
    if behaviour.mode == "refuse":
        yield chunk({"refusal": "I can't help with that."})
        output = 6
    elif tool := _wanted_tool(body):
        call = {"index": 0, "id": "call_1", "type": "function"}
        yield chunk({"tool_calls": [{**call, "function": {"name": tool, "arguments": ""}}]})
        for part in _ARGUMENTS:
            yield chunk({"tool_calls": [{"index": 0, "function": {"arguments": part}}]})
        output, finish = 9, "tool_calls"
    else:
        async for word in _paced(behaviour, body["model"]):
            yield chunk({"content": word})
            output += 1
    yield chunk({}, finish)
    if body.get("stream_options") == {"include_usage": True}:
        prompt = _input_tokens(body)
        usage = {
            "prompt_tokens": prompt,
            "completion_tokens": output,
            "total_tokens": prompt + output,
            "prompt_tokens_details": {"cached_tokens": prompt // 2},
        }
        yield _sse({"id": "x", "choices": [], "usage": usage})
    yield b"data: [DONE]\n\n"


async def _anthropic(body: Json, behaviour: Behaviour) -> AsyncIterator[bytes]:
    def event(name: str, **data: Any) -> bytes:
        return _sse({"type": name, **data}, event=name)

    prompt = _input_tokens(body)
    usage = {
        "input_tokens": prompt - prompt // 2,
        "cache_read_input_tokens": prompt // 2,
        "cache_creation_input_tokens": 0,
        "output_tokens": 1,
    }
    yield event("message_start", message={"id": "msg_1", "role": "assistant", "usage": usage})
    yield event("ping")
    if behaviour.mode == "error_in_stream":
        yield event("error", error={"type": "overloaded_error", "message": "simulated"})
        return
    output = 0
    stop = "end_turn"
    if behaviour.mode == "refuse":
        stop, output = "refusal", 1
    elif tool := _wanted_tool(body):
        # A thinking block first, as current models send: the tool is not block 0.
        yield event(
            "content_block_start", index=0, content_block={"type": "thinking", "thinking": ""}
        )
        yield event(
            "content_block_delta", index=0, delta={"type": "signature_delta", "signature": "s"}
        )
        yield event("content_block_stop", index=0)
        block: Json = {"type": "tool_use", "id": "toolu_1", "name": tool, "input": {}}
        yield event("content_block_start", index=1, content_block=block)
        for part in _ARGUMENTS:
            delta = {"type": "input_json_delta", "partial_json": part}
            yield event("content_block_delta", index=1, delta=delta)
        yield event("content_block_stop", index=1)
        output, stop = 9, "tool_use"
    else:
        yield event("content_block_start", index=0, content_block={"type": "text", "text": ""})
        async for word in _paced(behaviour, body["model"]):
            yield event("content_block_delta", index=0, delta={"type": "text_delta", "text": word})
            output += 1
        yield event("content_block_stop", index=0)
    yield event("message_delta", delta={"stop_reason": stop}, usage={"output_tokens": output})
    yield event("message_stop")


async def _ollama(body: Json, behaviour: Behaviour) -> AsyncIterator[bytes]:
    def line(message: Json, **extra: Any) -> bytes:
        data = {"model": body["model"], "message": message, "done": False, **extra}
        return json.dumps(data, ensure_ascii=False).encode() + b"\n"

    if behaviour.mode == "error_in_stream":
        yield b'{"error": "simulated"}\n'
        return
    output = 0
    if tool := _wanted_tool(body):
        call = {"function": {"name": tool, "arguments": {"city": "Paris"}}}
        yield line({"role": "assistant", "content": "", "tool_calls": [call]})
        output = 9
    else:
        async for word in _paced(behaviour, body["model"]):
            yield line({"role": "assistant", "content": word})
            output += 1
    yield line(
        {"role": "assistant", "content": ""},
        done=True,
        done_reason="stop",
        prompt_eval_count=_input_tokens(body),
        eval_count=output,
    )


async def _paced(behaviour: Behaviour, model: str) -> AsyncIterator[str]:
    words = _words(behaviour, model)
    for i, word in enumerate(words):
        if i == len(words) // 2:
            if behaviour.mode == "die_mid_stream":
                raise ConnectionResetError("simulated crash")
            if behaviour.mode == "stall_mid_stream":
                await asyncio.sleep(3600)
        if i and behaviour.chunk_delay_s:
            await asyncio.sleep(behaviour.chunk_delay_s)
        yield word


type Renderer = Callable[[Json, Behaviour], AsyncIterator[bytes]]


def _error(vendor: str, mode: str) -> Response:
    """The status and body each vendor really uses for a failure."""
    openai = {
        "server_error": (500, "server_error", None),
        "overloaded": (503, "server_error", None),
        "rate_limited": (429, "requests", "rate_limit_exceeded"),
        "quota": (429, "insufficient_quota", "insufficient_quota"),
        "bad_credentials": (401, "invalid_request_error", "invalid_api_key"),
        "invalid_request": (400, "invalid_request_error", None),
        "context_length": (400, "invalid_request_error", "context_length_exceeded"),
    }
    anthropic = {
        "server_error": (500, "api_error", "Internal server error"),
        "overloaded": (529, "overloaded_error", "Overloaded"),
        "rate_limited": (429, "rate_limit_error", "Rate limited"),
        "quota": (400, "invalid_request_error", "Your credit balance is too low"),
        "bad_credentials": (401, "authentication_error", "invalid x-api-key"),
        "invalid_request": (400, "invalid_request_error", "messages: invalid"),
        "context_length": (400, "invalid_request_error", "prompt is too long: 9 > 8 maximum"),
    }
    headers = {"retry-after": "7"} if mode == "rate_limited" else {}
    if vendor == "anthropic":
        status, kind, message = anthropic[mode]
        body: Json = {"type": "error", "error": {"type": kind, "message": message}}
    elif vendor == "openai":
        status, kind, code = openai[mode]
        body = {"error": {"message": f"simulated {mode}", "type": kind, "code": code}}
    else:
        status = openai[mode][0]
        body = {"error": f"simulated {mode}"}
    return JSONResponse(body, status_code=status, headers=headers)


def create_app() -> FastAPI:
    app = FastAPI(title="Fake provider")
    behaviours: dict[str, Behaviour] = {}
    calls: Counter[str] = Counter()
    disconnects: Counter[str] = Counter()
    bodies: dict[str, Json] = {}

    async def respond(request: Request, vendor: str, render: Renderer) -> Response:
        body: Json = await request.json()
        model: str = body["model"]
        behaviour = behaviours.get(model, Behaviour())
        calls[model] += 1
        bodies[model] = body
        mode = behaviour.mode
        if random.random() < behaviour.error_rate:  # noqa: S311
            mode = "server_error"
        if mode == "stall":
            await asyncio.sleep(3600)
        if mode not in {"ok", "error_in_stream", "die_mid_stream", "stall_mid_stream", "refuse"}:
            return _error(vendor, mode)

        async def stream() -> AsyncIterator[bytes]:
            finished = False
            try:
                await asyncio.sleep(behaviour.first_token_delay_s)
                async for data in render(body, behaviour):
                    yield data
                finished = True
            finally:
                disconnects[model] += not finished

        media_type = "application/x-ndjson" if vendor == "ollama" else "text/event-stream"
        return StreamingResponse(stream(), media_type=media_type)

    @app.post("/v1/chat/completions")
    async def openai(request: Request) -> Response:  # pyright: ignore[reportUnusedFunction]
        return await respond(request, "openai", _openai)

    @app.post("/v1/messages")
    async def anthropic(request: Request) -> Response:  # pyright: ignore[reportUnusedFunction]
        return await respond(request, "anthropic", _anthropic)

    @app.post("/api/chat")
    async def ollama(request: Request) -> Response:  # pyright: ignore[reportUnusedFunction]
        return await respond(request, "ollama", _ollama)

    @app.put("/control/{model}")
    async def control(model: str, behaviour: Behaviour) -> Behaviour:  # pyright: ignore[reportUnusedFunction]
        behaviours[model] = behaviour
        return behaviour

    @app.get("/control/{model}")
    async def inspect(model: str) -> Json:  # pyright: ignore[reportUnusedFunction]
        return {
            "calls": calls[model],
            "disconnects": disconnects[model],
            "last_body": bodies.get(model),
        }

    @app.delete("/control")
    async def reset() -> None:  # pyright: ignore[reportUnusedFunction]
        for state in (behaviours, calls, disconnects, bodies):
            state.clear()

    return app
