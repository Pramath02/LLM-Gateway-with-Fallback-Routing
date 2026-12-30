"""Responses that notice when the client leaves."""

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine
from typing import Any

from starlette.responses import Response
from starlette.types import Receive, Scope, Send


class ClientGone(Exception):
    """The client closed the connection before the work was done."""


async def _until_gone(receive: Receive) -> None:
    while (await receive())["type"] != "http.disconnect":
        pass


async def while_connected[T](receive: Receive, work: Coroutine[Any, Any, T]) -> T:
    """Run `work`, cancelling it and raising ClientGone if the client disconnects."""
    working = asyncio.create_task(work)
    leaving = asyncio.create_task(_until_gone(receive))
    try:
        await asyncio.wait({working, leaving}, return_when=asyncio.FIRST_COMPLETED)
        if working.done():
            return working.result()
        raise ClientGone
    finally:
        working.cancel()
        leaving.cancel()
        await asyncio.gather(working, leaving, return_exceptions=True)


class EventStream(Response):
    """Server-sent events. Calls `on_close` exactly once, however the stream ends."""

    def __init__(
        self,
        chunks: AsyncGenerator[bytes],
        headers: dict[str, str],
        on_close: Callable[[bool], None],
    ) -> None:
        super().__init__(
            headers={
                **headers,
                "cache-control": "no-cache",
                "x-accel-buffering": "no",  # stops nginx from holding tokens back
            },
            media_type="text/event-stream",
        )
        del self.headers["content-length"]
        self._chunks = chunks
        self._on_close = on_close

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        completed = False
        try:
            await while_connected(receive, self._send_all(send))
            completed = True
        except (ClientGone, OSError):
            pass  # nobody is left to tell
        finally:
            await self._chunks.aclose()
            self._on_close(completed)

    async def _send_all(self, send: Callable[[dict[str, Any]], Awaitable[None]]) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": self.status_code,
                "headers": self.raw_headers,
            }
        )
        # Each send waits for the client to keep up, which slows the provider in turn.
        async for chunk in self._chunks:
            await send({"type": "http.response.body", "body": chunk, "more_body": True})
        await send({"type": "http.response.body", "body": b"", "more_body": False})
