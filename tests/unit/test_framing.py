from collections.abc import AsyncIterator

import httpx2 as httpx
import pytest

from gateway.providers.base import iter_sse


@pytest.mark.parametrize("size", [1, 2, 3, 7, 1000])
async def test_events_survive_any_split(size: int) -> None:
    """Networks split data anywhere, including inside a character."""
    raw = 'event: x\r\ndata: {"t":"🙂"}\r\n\r\n: comment\n\ndata: a\u2028b\n\ndata: end'.encode()

    async def pieces() -> AsyncIterator[bytes]:
        for i in range(0, len(raw), size):
            yield raw[i : i + size]

    events = [e.decode() async for e in iter_sse(httpx.Response(200, content=pieces()))]
    assert events == ['{"t":"🙂"}', "a\u2028b", "end"]
