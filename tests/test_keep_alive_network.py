"""The 5.10 HTTP/1 keep-alive rules over real sockets and the real clock.

A client must see ``Connection: close`` in the head before it would reuse
the socket, and then a clean EOF (a lingering close, not a reset). A normal
keep-alive request still keeps its connection. The protocol-level cases are
in tests/cython/test_keep_alive_rules.py.
"""

from __future__ import annotations

import asyncio
import contextlib
import time

from stario import App, Context, Route, Writer
from tests.client.net import serve_app

GIB = 1 << 30


async def _head(reader: asyncio.StreamReader) -> bytes:
    async with asyncio.timeout(5):
        return (await reader.readuntil(b"\r\n\r\n")).lower()


async def _response(reader: asyncio.StreamReader) -> tuple[bytes, bytes]:
    head = await _head(reader)
    length = 0
    for line in head.split(b"\r\n"):
        if line.startswith(b"content-length:"):
            length = int(line.split(b":", 1)[1])
    async with asyncio.timeout(5):
        body = await reader.readexactly(length) if length else b""
    return head, body


def _connection(head: bytes) -> list[bytes]:
    return [
        line.split(b":", 1)[1].strip()
        for line in head.split(b"\r\n")
        if line.startswith(b"connection:")
    ]


async def _eof(reader: asyncio.StreamReader) -> bytes:
    async with asyncio.timeout(5):
        return await reader.read()


def _app() -> App:
    app = App()

    async def deny(_c: Context, w: Writer) -> None:
        w.text("no", status=401)

    async def echo(c: Context, w: Writer) -> None:
        body = await c.req.body(max_size=2 << 20)
        w.text(str(len(body)))

    async def page(c: Context, w: Writer) -> None:
        w.text(c.req.path)

    app.add(Route("POST /upload"), deny)
    app.add(Route("POST /echo"), echo)
    app.add(Route("GET /a"), page)
    app.add(Route("GET /b"), page)
    return app


async def test_a_401_to_a_1_gib_upload_says_close_then_eof_not_reset() -> None:
    async with serve_app(_app()) as served:
        reader, writer = await asyncio.open_connection("127.0.0.1", served.port)

        async def upload() -> None:
            chunk = b"y" * 65536
            with contextlib.suppress(ConnectionError):
                while True:
                    writer.write(chunk)
                    await writer.drain()

        writer.write(
            b"POST /upload HTTP/1.1\r\nHost: t\r\nContent-Length: %d\r\n\r\n" % GIB
        )
        sender = asyncio.create_task(upload())
        try:
            head, body = await _response(reader)
            assert head.startswith(b"http/1.1 401")
            assert _connection(head) == [b"close"]
            assert body == b"no"
            started = time.monotonic()
            # FIN right after the response, while the client still sends.
            assert await _eof(reader) == b""
            assert time.monotonic() - started < 1.0
        finally:
            sender.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await sender
            writer.close()


async def test_a_normal_keep_alive_request_still_keeps_the_connection() -> None:
    async with serve_app(_app()) as served:
        reader, writer = await asyncio.open_connection("127.0.0.1", served.port)
        try:
            writer.write(b"GET /a HTTP/1.1\r\nHost: t\r\n\r\n")
            head, body = await _response(reader)
            assert _connection(head) == []
            assert body == b"/a"
            big = 1 << 20
            writer.write(
                b"POST /echo HTTP/1.1\r\nHost: t\r\nContent-Length: %d\r\n\r\n" % big
                + b"y" * big
            )
            head, body = await _response(reader)
            assert _connection(head) == []
            assert body == str(big).encode()
            writer.write(b"GET /b HTTP/1.1\r\nHost: t\r\n\r\n")
            head, body = await _response(reader)
            assert _connection(head) == []
            assert body == b"/b"
            assert served.accepted == 1
        finally:
            writer.close()


async def test_a_response_during_shutdown_says_close_then_eof() -> None:
    app = _app()
    async with serve_app(app) as served:
        reader, writer = await asyncio.open_connection("127.0.0.1", served.port)
        try:
            writer.write(b"GET /a HTTP/1.1\r\nHost: t\r\n\r\n")
            head, _ = await _response(reader)
            assert _connection(head) == []
            app.signal_shutdown()
            writer.write(b"GET /b HTTP/1.1\r\nHost: t\r\n\r\n")
            head, body = await _response(reader)
            assert _connection(head) == [b"close"]
            assert body == b"/b"
            assert await _eof(reader) == b""
        finally:
            writer.close()


async def test_trailers_over_max_header_bytes_give_431_then_eof() -> None:
    async with serve_app(_app()) as served:
        reader, writer = await asyncio.open_connection("127.0.0.1", served.port)
        try:
            writer.write(
                b"POST /echo HTTP/1.1\r\nHost: t\r\nTransfer-Encoding: chunked\r\n\r\n"
                b"3\r\nabc\r\n0\r\nX-Big: " + b"a" * (100 * 1024) + b"\r\n\r\n"
                b"GET /a HTTP/1.1\r\nHost: t\r\n\r\n"
            )
            head, _ = await _response(reader)
            assert head.startswith(b"http/1.1 431")
            assert _connection(head) == [b"close"]
            with contextlib.suppress(ConnectionResetError):
                assert await _eof(reader) == b""
        finally:
            writer.close()


async def test_http10_keep_alive_is_confirmed_and_the_socket_reused() -> None:
    async with serve_app(_app()) as served:
        reader, writer = await asyncio.open_connection("127.0.0.1", served.port)
        try:
            for path in (b"/a", b"/b"):
                writer.write(
                    b"GET %s HTTP/1.0\r\nConnection: keep-alive\r\n\r\n" % path
                )
                head, body = await _response(reader)
                assert _connection(head) == [b"keep-alive"]
                assert body == path
            assert served.accepted == 1
            writer.write(b"GET /a HTTP/1.0\r\n\r\n")
            head, _ = await _response(reader)
            assert b"keep-alive" not in head
            assert await _eof(reader) == b""
        finally:
            writer.close()
