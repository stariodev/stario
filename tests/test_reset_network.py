"""The 5.10 reset rules over real sockets and the real clock.

These run on a plain event loop, not `VirtualTimeLoop`: a handler that spins
on `write()` + `drain()` never lets a virtual clock jump, and the 5 s cancel
after a close is wall time here. From the review of the first 5.10 reset change (r5b, r10,
r12).
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import socket
import time
import warnings

import pytest

from stario import App, Context, Route, Writer
from stario.http.client import Client, Transport
from tests.client.net import serve_app
from tests.cython import h2wire as h2

AFTER_CLOSE = 5.0  # protocol.pyx H2_ABANDONED_AFTER_CLOSE
ABANDONED_MAX = 64  # protocol.pyx H2_ABANDONED_MAX


def _get(sid: int, path: str = "/") -> bytes:
    return h2.pack_frame(
        h2.TYPE_HEADERS,
        h2.FLAG_END_HEADERS | h2.FLAG_END_STREAM,
        sid,
        h2.encode_request(path=path),
    )


def _rst(sid: int) -> bytes:
    return h2.pack_frame(
        h2.TYPE_RST_STREAM, 0, sid, h2.NGHTTP2_CANCEL.to_bytes(4, "big")
    )


def _ping(port: int) -> tuple[float, bytes]:
    with socket.create_connection(("127.0.0.1", port)) as s:
        s.settimeout(20)
        t = time.monotonic()
        s.sendall(b"GET /ping HTTP/1.1\r\nHost: t\r\nConnection: close\r\n\r\n")
        data = s.recv(1000)
        return time.monotonic() - t, data


@pytest.mark.parametrize("protocol", ["http/1.1", "h2"])
async def test_a_write_and_drain_loop_does_not_hold_the_loop_after_the_client_left(
    protocol: str,
) -> None:
    """Reviewer's r5b: `write(); await drain()` with a synchronous source
    that never checks. When the client is gone, drain() still yields once,
    so the server keeps answering; no write or drain raises or warns, and
    `w.disconnected` turns True."""
    app = App()
    info: dict[str, object] = {"end": None, "loops": 0, "disconnected": None}
    gone: list[float] = []
    stop = asyncio.Event()

    async def download(_c: Context, w: Writer) -> None:
        w.write_headers(200)
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            while not stop.is_set():
                w.write(b"x" * 65536)
                await w.drain()
                if gone:
                    info["loops"] = int(info["loops"]) + 1  # type: ignore[call-overload]
        info["disconnected"] = w.disconnected
        info["end"] = True

    async def ping(_c: Context, w: Writer) -> None:
        w.text("pong")

    app.add(Route("GET /dl"), download)
    app.add(Route("GET /ping"), ping)
    async with serve_app(app) as served:
        reader, writer = await asyncio.open_connection("127.0.0.1", served.port)
        if protocol == "h2":
            writer.write(
                h2.H2_PREFACE + h2.pack_frame(h2.TYPE_SETTINGS, 0, 0) + _get(1, "/dl")
            )
        else:
            writer.write(b"GET /dl HTTP/1.1\r\nHost: t\r\n\r\n")
        await reader.read(65536)
        await asyncio.sleep(0.3)  # the handler is parked in drain()
        gone.append(time.monotonic())
        if protocol == "h2":
            writer.write(_rst(1))
            await writer.drain()
        else:
            writer.transport.abort()
        await asyncio.sleep(0.2)
        took, data = await asyncio.to_thread(_ping, served.port)
        assert data.startswith(b"HTTP/1.1 200")
        assert took < 0.1, took
        await asyncio.sleep(1)
        assert info["end"] is None
        assert int(info["loops"]) > 100  # type: ignore[call-overload]
        stop.set()
        async with asyncio.timeout(2):
            while info["end"] is None:
                await asyncio.sleep(0.05)
        assert info["disconnected"] is True
        await app.drain_tasks()
        assert not app.tasks
        writer.close()


async def test_stario_client_over_one_h2_connection_loses_nothing() -> None:
    """Reviewer's r12: Stario's own client, 64 requests in flight, handlers
    that work 50 ms after the response. 3000 requests, 0 failures."""
    app = App()

    async def h(_c: Context, w: Writer) -> None:
        w.text("ok")
        await asyncio.sleep(0.05)

    app.add(Route("GET /"), h)
    results: collections.Counter[object] = collections.Counter()
    async with serve_app(app) as served:
        transport = Transport(cleartext_http2=True)
        async with Client(base_url=served.base, transport=transport) as api:
            sem = asyncio.Semaphore(64)

            async def one() -> None:
                async with sem:
                    try:
                        r = await api.get("/")
                        results[r.status_code] += 1
                    except Exception as exc:
                        results[type(exc).__name__] += 1

            await asyncio.gather(*(one() for _ in range(3000)))
        assert results == {200: 3000}
        assert served.accepted == 1
        await app.drain_tasks()


async def test_reset_handlers_do_not_outlive_their_dropped_connections() -> None:
    """Reviewer's r10: connections that flood HEADERS + RST_STREAM against
    sleeping handlers, then drop. Each holds at most 64 reset handlers, and
    those are cancelled 5 s after their connection closed."""
    app = App()

    async def slow(_c: Context, _w: Writer) -> None:
        await asyncio.sleep(3600)

    app.add(Route("GET /"), slow)
    k = 10
    async with serve_app(app) as served:
        for _ in range(k):
            _reader, writer = await asyncio.open_connection("127.0.0.1", served.port)
            writer.write(
                h2.H2_PREFACE
                + h2.pack_frame(h2.TYPE_SETTINGS, 0, 0)
                + b"".join(_get(s) + _rst(s) for s in range(1, 2000, 2))
            )
            with contextlib.suppress(ConnectionError, OSError):
                await writer.drain()
            await asyncio.sleep(0.05)
            writer.transport.abort()
        await asyncio.sleep(0.3)
        assert served.open == 0
        assert 0 < len(app.tasks) <= k * ABANDONED_MAX
        # The per-loop tick (1 s here) cancels them 5 s after the close.
        async with asyncio.timeout(AFTER_CLOSE + 3):
            while app.tasks:
                await asyncio.sleep(0.1)
