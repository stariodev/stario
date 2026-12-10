"""Decoding never starves the event loop, on a real clock.

A hostile body can decode for a long time without waiting for input; the
exchange deadline must still end it. (Virtual time does not move while
code runs without waiting, so this test uses the real loop.)
"""

from __future__ import annotations

import asyncio
import time

import pytest

from stario.http.client import Client
from stario_cython.codecs import zstd_compress
from tests.client.helpers import Canned

# zstd frames may follow each other: 2000 frames of 64 MiB of zeros are
# 128 GiB of output from a body of a few megabytes.
FRAME = zstd_compress(bytes(64 * 1024 * 1024))
BODY = FRAME * 2000
ANSWER = (
    b"HTTP/1.1 200 OK\r\ncontent-encoding: zstd\r\ncontent-length: %d\r\n\r\n"
    % len(BODY)
    + BODY
)


async def read_all(api: Client) -> None:
    async with api.stream("GET", "/") as response:
        async for _ in response.iter_bytes():
            pass


async def test_a_long_decode_meets_the_deadline_on_a_stream() -> None:
    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    beat = asyncio.create_task(ticker())
    try:
        async with Client(
            base_url="https://x.test",
            transport=Canned(ANSWER),
            timeout=0.5,
            max_response_bytes=None,
        ) as api:
            start = time.monotonic()
            with pytest.raises(TimeoutError):
                await read_all(api)
            assert time.monotonic() - start < 2.0
    finally:
        beat.cancel()
    assert ticks >= 10, "the loop was starved"


async def test_a_long_decode_meets_the_deadline_on_a_whole_response() -> None:
    async with Client(
        base_url="https://x.test",
        transport=Canned(ANSWER),
        timeout=0.05,
        max_response_bytes=None,
    ) as api:
        start = time.monotonic()
        with pytest.raises(TimeoutError, match=r"within 0\.05s"):
            await api.get("/")
        assert time.monotonic() - start < 2.0
