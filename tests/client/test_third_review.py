"""Defects found by the third review of the client (5.10.0 release, December 2026).

Each test failed on the reviewed commit (dce4dba).
"""

from __future__ import annotations

import asyncio
import socket
from collections.abc import AsyncIterator
from typing import Any

import pytest

from stario import App, Context, Route, Writer
from stario.http.client import AppTransport, Client, ProtocolError, Request, Transport
from stario.http.client._models import Response
from stario.http.headers import Headers
from stario.testing import TestClient
from tests.client import h2peer as h2
from tests.client.helpers import Canned
from tests.client.net import (
    TIMER_SLACK,
    Raw,
    connect_proxy,
    ok,
    read_request,
    serve_app,
    serve_raw,
)

# -- repr --------------------------------------------------------------------


def test_repr_hides_the_query_as_error_messages_do() -> None:
    request = Request("GET", "https://user:pw@api.example.com/v1/items?key=secret#top")
    response = Response(200, Headers(), request=request)
    for text in (repr(request), repr(response)):
        assert "secret" not in text
        assert "pw" not in text
        assert "top" not in text
        assert "api.example.com/v1/items" in text
    assert repr(response) == "<Response [200] https://***@api.example.com/v1/items>"


# -- iter_lines ----------------------------------------------------------------


class _Pieces:
    """A body that hands out fixed raw pieces; records how it ended."""

    def __init__(self, pieces: list[bytes]) -> None:
        self.pieces = list(pieces)
        self.ended: str | None = None

    async def next_chunk(
        self, deadline: float | None, idle: float | None
    ) -> bytes | None:
        return self.pieces.pop(0) if self.pieces else None

    def check_loop(self) -> None:
        return None

    async def finish(self, deadline: float | None) -> None:
        self.ended = "finish"

    async def close(self, deadline: float | None, failed: bool = False) -> None:
        self.ended = "failed" if failed else "close"


def _streamed(*pieces: bytes) -> tuple[Response, _Pieces]:
    body = _Pieces(list(pieces))
    return Response(
        200, Headers(), request=Request("GET", "http://x/"), body=body
    ), body


async def _lines(response: Response, limit: int) -> list[str]:
    return [line async for line in response.iter_lines(max_line_length=limit)]


async def test_iter_lines_bounds_a_line_that_never_ends() -> None:
    """A server that sends 2 MiB with no line feed: 5.10.0 held all of it."""
    response, body = _streamed(*[b"x" * 65536] * 32)
    with pytest.raises(ProtocolError, match="max_line_length"):
        async for _ in response.iter_lines():
            pass
    assert body.ended == "failed"
    assert body.pieces  # it stopped reading at the limit, not at the end


@pytest.mark.parametrize(
    "pieces",
    [
        [b"abc\n0123456789AB\nz\n"],  # the long line inside one piece
        [b"abc\n01234", b"56789AB\nz\n"],  # across two pieces
        [b"abc\n0123456789", b"AB", b"\nz\n"],  # open at the limit, then over
        [b"abc\n0123456789AB"],  # the last, open line
    ],
)
async def test_iter_lines_limit_does_not_depend_on_the_split(
    pieces: list[bytes],
) -> None:
    response, _ = _streamed(*pieces)
    with pytest.raises(ProtocolError, match=r"max_line_length \(10 characters\)"):
        await _lines(response, 10)


async def test_iter_lines_at_the_limit_passes() -> None:
    response, _ = _streamed(b"0123456789\n01234", b"56789\r\n", b"ab")
    assert await _lines(response, 10) == ["0123456789", "0123456789", "ab"]
    with pytest.raises(ValueError, match="max_line_length"):
        await _lines(_streamed(b"a")[0], 0)


async def test_iter_lines_counts_the_line_without_its_cr() -> None:
    response, _ = _streamed(b"0123456789", b"\r", b"\n", b"0123456789A\r\n")
    with pytest.raises(ProtocolError):
        await _lines(response, 10)
    response, _ = _streamed(b"0123456789", b"\r", b"\n", b"0123456789\r\n")
    assert await _lines(response, 10) == ["0123456789", "0123456789"]


# -- HTTP proxy: absolute form ---------------------------------------------------


async def test_a_fragment_never_reaches_an_http_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hand-built `Request` with `#frag`: 5.10.0 sent it in the absolute target."""
    loop = asyncio.get_running_loop()
    real = loop.getaddrinfo

    async def lookup(host: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(host, str) and host.endswith(".test"):
            raise socket.gaierror(socket.EAI_NONAME, "not known")
        return await real(host, *args, **kwargs)

    monkeypatch.setattr(loop, "getaddrinfo", lookup)
    app = App()

    async def show(c: Context, w: Writer) -> None:
        w.text(c.req.path)

    app.add(Route("GET /show"), show)
    async with serve_app(app) as served, connect_proxy(served.port) as proxy:
        transport = Transport(proxy=proxy.url)
        async with Client(transport=transport) as api:
            response = await api.send(
                Request("GET", "http://api.example.test:8080/show?q=1#frag")
            )
            assert response.status_code == 200
            await response.aclose()
        await transport.aclose()
    head = proxy.heads[0].decode()
    assert head.startswith("GET http://api.example.test:8080/show?q=1 HTTP/1.1\r\n")


# -- redirect hops: the 2 KiB read ignores errors --------------------------------

_HOP_BODIES = {
    "corrupt gzip": b"content-encoding: gzip\r\ncontent-length: 5\r\n\r\nxxxxx",
    "cut short": b"content-length: 100\r\n\r\nonly ten b",
    "chunked framing broken": b"transfer-encoding: chunked\r\n\r\nzz\r\n",
}


@pytest.mark.parametrize("hop", list(_HOP_BODIES))
async def test_a_broken_redirect_hop_body_does_not_fail_the_call(hop: str) -> None:
    """Go ignores errors while it drains a hop; 5.10.0 failed the whole call."""

    async def handler(
        raw: Raw, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        while True:
            head = await read_request(reader)
            raw.requests.append(head)
            if head.startswith(b"GET /a "):
                writer.write(
                    b"HTTP/1.1 302 Found\r\nlocation: /b\r\n" + _HOP_BODIES[hop]
                )
                await writer.drain()
                if hop == "cut short":
                    writer.close()
                    return
            else:
                writer.write(ok(b"final"))
                await writer.drain()

    async with serve_raw(handler) as raw, Client(follow_redirects=True) as api:
        response = await api.get(raw.base + "/a")
        assert response.status_code == 200
        assert response.content == b"final"
        assert [hop.status_code for hop in response.history] == [302]
        assert response.history[0].content == b""
    # The broken hop's connection was not used again.
    assert raw.connections == 2


# -- TestClient: a redirect chain that fails is still recorded -------------------


def _loop_app() -> App:
    app = App()

    async def loop(c: Context, w: Writer) -> None:
        w.redirect("/loop", 302)

    async def to_slow(c: Context, w: Writer) -> None:
        w.redirect("/slow", 307)

    async def slow(c: Context, w: Writer) -> None:
        await asyncio.sleep(60)
        w.text("late")

    app.add(Route("GET /loop"), loop)
    app.add(Route("GET /to-slow"), to_slow)
    app.add(Route("GET /slow"), slow)
    return app


async def test_too_many_redirects_records_every_hop_as_59_did() -> None:
    async with TestClient(_loop_app(), max_redirects=3) as client:
        with pytest.raises(RuntimeError, match="Too many redirects"):
            await client.get("/loop")
        # 5.9 sent max_redirects + 1 requests and recorded each.
        assert [e.response.status_code for e in client.exchanges] == [302] * 4
        assert [len(e.response.history) for e in client.exchanges] == [0, 1, 2, 3]
        assert client.exchanges[0].request.path == "/loop"


async def test_a_timeout_after_a_redirect_records_the_hop_before_it() -> None:
    async with TestClient(_loop_app()) as client:
        with pytest.raises(TimeoutError):
            await client.get("/to-slow", timeout=1)
        assert [e.request.path for e in client.exchanges] == ["/to-slow"]
        assert client.exchanges[0].response.status_code == 307


# -- zstd: the window is capped at 8 MiB (RFC 9659) ------------------------------


def _zstd_frame(window_log: int, size: int) -> bytes:
    """A streamed frame: no content size, so its header asks for 2^window_log."""
    from stario_cython.codecs import ZstdEncoder

    encoder = ZstdEncoder(3, window_log)
    return encoder.block(b"a" * size) + encoder.finish()


def _zstd_answer(frame: bytes) -> bytes:
    return (
        b"HTTP/1.1 200 OK\r\ncontent-encoding: zstd\r\ncontent-length: %d\r\n\r\n"
        % len(frame)
        + frame
    )


async def test_a_zstd_window_over_8_mib_is_refused_before_it_is_allocated() -> None:
    """5.10.0: a 1 KB frame asking for a 128 MiB window made the stream hold 128 MiB."""
    frame = _zstd_frame(27, 20 << 20)
    assert len(frame) < 10_000
    client = Client(transport=Canned(_zstd_answer(frame)), max_response_bytes=None)
    with pytest.raises(ProtocolError, match="RFC 9659"):
        await client.get("http://h/")
    just_over = _zstd_frame(24, 20 << 20)
    client = Client(transport=Canned(_zstd_answer(just_over)), max_response_bytes=None)
    with pytest.raises(ProtocolError, match="RFC 9659"):
        await client.get("http://h/")


async def test_a_zstd_window_of_8_mib_decodes() -> None:
    frame = _zstd_frame(23, 20 << 20)
    client = Client(transport=Canned(_zstd_answer(frame)), max_response_bytes=None)
    response = await client.get("http://h/")
    assert response.content == b"a" * (20 << 20)


def test_the_codec_keeps_libzstd_limit_unless_asked() -> None:
    from stario.exceptions import StarioError
    from stario_cython.codecs import ZstdDecoder

    frame = _zstd_frame(24, 20 << 20)
    assert len(ZstdDecoder().decompress(frame, 0)) == 20 << 20
    with pytest.raises(StarioError, match="window_log_max 23"):
        ZstdDecoder(23).decompress(frame, 65536)
    with pytest.raises(ValueError, match="window_log_max"):
        ZstdDecoder(5)


# -- TestClient: a test's own content-length and transfer-encoding ---------------


def _echo_app() -> App:
    app = App()

    async def echo(c: Context, w: Writer) -> None:
        body = await c.req.body()
        w.text(f"{c.req.headers.get('content-length')}|{body.decode()}")

    async def stream(c: Context, w: Writer) -> None:
        w.text(f"{c.req.headers.get('content-length')}")

    app.add(Route("POST /echo"), echo)
    app.add(Route("POST /stream"), stream)
    return app


async def test_testclient_drops_a_content_length_and_warns_at_the_test() -> None:
    """5.9 overwrote it with the body's length; 5.10.0 raised ValueError."""
    async with TestClient(_echo_app()) as client:
        with pytest.warns(DeprecationWarning, match="'content-length'") as caught:
            r = await client.post(
                "/echo", headers={"Content-Length": "999"}, content=b"hello"
            )
        assert (r.status_code, r.text) == (200, "5|hello")
        assert caught[0].filename == __file__
        with pytest.warns(DeprecationWarning, match="'content-length'") as caught:
            async with client.stream(
                "POST", "/stream", headers={"content-length": "1"}, content=b"abc"
            ) as streamed:
                assert await streamed.body() == b"3"
        assert caught[0].filename == __file__


async def test_testclient_sends_a_transfer_encoding_and_the_app_answers_400() -> None:
    """5.9 sent it next to its own content-length; the app answered 400."""
    async with TestClient(_echo_app()) as client:
        with pytest.warns(DeprecationWarning, match="'transfer-encoding'") as caught:
            r = await client.post(
                "/echo",
                headers={"transfer-encoding": "chunked"},
                content=b"5\r\nhello\r\n0\r\n\r\n",
            )
        assert r.status_code == 400
        assert caught[0].filename == __file__
        assert (
            client.exchanges[-1].request.headers.get("transfer-encoding") == "chunked"
        )


async def test_testclient_over_http2_drops_content_length_and_refuses_framing() -> None:
    async with TestClient(_echo_app(), http2=True) as client:
        with pytest.warns(DeprecationWarning, match="'content-length'"):
            r = await client.post(
                "/echo", headers={"content-length": "9"}, content=b"hi"
            )
        assert r.text == "2|hi"
        with pytest.raises(ValueError, match="transfer-encoding"):
            await client.post(
                "/echo", headers={"transfer-encoding": "chunked"}, content=b"hi"
            )


async def test_stario_client_still_refuses_both() -> None:
    async with Client(
        base_url="http://app", transport=AppTransport(_echo_app())
    ) as client:
        for name in ("content-length", "transfer-encoding"):
            with pytest.raises(ValueError, match=name):
                await client.post("/echo", headers={name: "5"}, content=b"hello")


# -- TestClient: leaving a stream() block waits for the handler ------------------


def _slow_cleanup_app(log: list[str]) -> App:
    app = App()

    async def handler(c: Context, w: Writer) -> None:
        w.headers.set("content-type", "text/plain")
        w.write(b"hello\n")
        try:
            while not c.disconnected:
                await asyncio.sleep(0.05)
            await asyncio.sleep(7)  # slow cleanup after the client left
            log.append("cleanup done")
        except asyncio.CancelledError:
            log.append("cancelled")
            raise

    app.add(Route("GET /s"), handler)
    return app


async def test_leaving_a_testclient_stream_waits_for_the_handler_as_59_did() -> None:
    """5.10.0 cancelled the handler 5 s after the block; 5.9 waited until the deadline."""
    log: list[str] = []
    loop = asyncio.get_running_loop()
    async with TestClient(_slow_cleanup_app(log)) as client:
        started = loop.time()
        async with client.stream("GET", "/s") as response:
            async for _ in response.iter_bytes():
                break
        assert log == ["cleanup done"]
        assert 7 - TIMER_SLACK <= loop.time() - started < 8


async def test_leaving_a_testclient_stream_cancels_the_handler_at_the_deadline() -> (
    None
):
    log: list[str] = []
    loop = asyncio.get_running_loop()
    async with TestClient(_slow_cleanup_app(log)) as client:
        started = loop.time()
        async with client.stream("GET", "/s", timeout=3) as response:
            async for _ in response.iter_bytes():
                break
        assert log == ["cancelled"]
        assert 3 - TIMER_SLACK <= loop.time() - started < 3.5


async def test_apptransport_keeps_its_short_grace() -> None:
    log: list[str] = []
    loop = asyncio.get_running_loop()
    transport = AppTransport(_slow_cleanup_app(log))
    async with Client(base_url="http://app", transport=transport) as client:
        started = loop.time()
        async with client.stream("GET", "/s") as response:
            async for _ in response.iter_bytes():
                break
        assert log == ["cancelled"]
        assert 5 - TIMER_SLACK <= loop.time() - started < 5.5


# -- an upload does not hide a response that already arrived ---------------------


async def _endless() -> AsyncIterator[bytes]:
    chunk = b"x" * 65536
    for _ in range(2000):  # 128 MiB, more than any socket buffer
        yield chunk


async def test_h1_an_early_answer_ends_the_upload_and_is_returned(
    no_leaks: None,
) -> None:
    """The server answers 413 and stops reading without closing.

    5.10.0 waited for room to send the rest until the timeout, then said
    "no headers so far".
    """

    async def handler(
        raw: Raw, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        await reader.readuntil(b"\r\n\r\n")
        await asyncio.sleep(0.5)
        writer.write(
            b"HTTP/1.1 413 Content Too Large\r\ncontent-length: 8\r\n\r\ntoo much"
        )
        await writer.drain()
        await asyncio.sleep(60)  # stop reading, keep the connection

    loop = asyncio.get_running_loop()
    transport = Transport()
    async with (
        serve_raw(handler) as raw,
        Client(timeout=30, transport=transport) as api,
    ):
        started = loop.time()
        response = await api.post(raw.base + "/up", content=_endless())
        assert (response.status_code, response.content) == (413, b"too much")
        assert loop.time() - started < 1.5
        # The connection was out of step: it was closed, not pooled.
        await asyncio.sleep(0.05)
        assert transport.stats()[1:] == (0, 0)


async def test_h1_a_2xx_head_lets_the_upload_go_on() -> None:
    """A server that answers 200 at once and then reads the body (full duplex)."""
    size = 4 << 20

    async def handler(
        raw: Raw, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\n")
        await writer.drain()
        got = 0
        while True:
            line = await reader.readuntil(b"\r\n")
            n = int(line.strip(), 16)
            await reader.readexactly(n + 2)
            if n == 0:
                break
            got += n
        text = str(got).encode()
        writer.write(b"%x\r\n%s\r\n0\r\n\r\n" % (len(text), text))
        await writer.drain()

    async def body() -> AsyncIterator[bytes]:
        for _ in range(size // 65536):
            yield b"x" * 65536

    async with serve_raw(handler) as raw, Client(timeout=30) as api:
        response = await api.post(raw.base + "/up", content=body())
        assert response.content == str(size).encode()


async def test_h2_an_early_answer_ends_the_upload_with_no_error() -> None:
    """A complete 413, no RST and no WINDOW_UPDATE: the 64 KiB window is soon spent.

    5.10.0 waited for window until the timeout. Now the response comes back,
    and the stream ends with RST_STREAM NO_ERROR (RFC 9113 section 8.1).
    """
    codes: list[int] = []

    async def script(server: Any, conn: Any) -> None:
        await conn.preface()
        head = await conn.until(h2.HEADERS)
        conn.send(
            h2.headers(
                head.stream,
                h2.response_block(413, (b"content-length", b"3")),
                end=False,
            ),
            h2.data(head.stream, b"no!", end=True),
        )
        reset = await conn.until(h2.RST_STREAM, stream=head.stream)
        codes.append(int.from_bytes(reset.payload, "big"))
        await asyncio.sleep(60)

    loop = asyncio.get_running_loop()
    async with h2.serve_h2(script) as server:
        transport = Transport(cleartext_http2=True)
        async with Client(timeout=30, transport=transport) as api:
            started = loop.time()
            response = await api.post(server.base + "/up", content=_endless())
            assert (response.status_code, response.content) == (413, b"no!")
            assert response.http_version == "HTTP/2"
            assert loop.time() - started < 1
            for _ in range(20):
                if codes:
                    break
                await asyncio.sleep(0.01)
    assert codes == [0]  # NO_ERROR


# -- stall_timeout during a steady large upload ----------------------------------

_UPLOAD = 12 << 20  # about 5 s at 2.6 MB/s


def _small_buffer(writer: asyncio.StreamWriter) -> None:
    """A 64 KiB receive buffer (macOS grows it to 4 MiB): the kernel hides less
    of the body, so the client sees about how fast the server reads."""
    sock = writer.get_extra_info("socket")
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 64 * 1024)


async def _slow_reader(
    raw: Raw, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    """Reads about 2.6 MB/s, all the time: bytes never stop moving for 2 s."""
    _small_buffer(writer)
    head = await reader.readuntil(b"\r\n\r\n")
    length = next(
        int(line.split(b":")[1])
        for line in head.split(b"\r\n")
        if line.lower().startswith(b"content-length")
    )
    received = 0
    while received < length:
        chunk = await reader.read(256 * 1024)
        if not chunk:
            return
        received += len(chunk)
        await asyncio.sleep(0.1)
    writer.write(ok(str(received).encode()))
    await writer.drain()


async def test_h1_a_large_bytes_body_moving_steadily_is_not_a_stall() -> None:
    """5.10.0 wrote the body at once and saw no progress until the end: a stall."""
    async with (
        serve_raw(_slow_reader) as raw,
        Client(timeout=60, stall_timeout=2) as api,
    ):
        response = await api.post(raw.base + "/up", content=b"x" * _UPLOAD)
        assert response.content == str(_UPLOAD).encode()


async def test_h1_one_large_streamed_piece_moving_steadily_is_not_a_stall() -> None:
    async def body() -> AsyncIterator[bytes]:
        yield b"x" * _UPLOAD

    async with (
        serve_raw(_slow_reader) as raw,
        Client(timeout=60, stall_timeout=2) as api,
    ):
        response = await api.post(
            raw.base + "/up", content=body(), headers={"content-length": str(_UPLOAD)}
        )
        assert response.content == str(_UPLOAD).encode()


async def test_h1_a_large_bytes_body_still_stalls_when_bytes_stop() -> None:
    async def stuck(
        raw: Raw, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        await reader.readuntil(b"\r\n\r\n")
        await asyncio.sleep(60)  # reads nothing more

    loop = asyncio.get_running_loop()
    async with serve_raw(stuck) as raw, Client(timeout=60, stall_timeout=2) as api:
        started = loop.time()
        with pytest.raises(TimeoutError, match="stall_timeout"):
            await api.post(raw.base + "/up", content=b"x" * _UPLOAD)
        assert loop.time() - started < 4


async def test_h2_a_large_window_flushed_steadily_is_not_a_stall() -> None:
    """The server grants a 32 MiB window and reads at about 2.6 MB/s.

    5.10.0 flushed the whole window in one write; nghttp2 took the body
    bytes (the progress marks) at once, and the 2 s stall_timeout fired.
    """

    async def script(server: Any, conn: Any) -> None:
        _small_buffer(conn.writer)
        await conn.preface((h2.S_INITIAL_WINDOW, 32 << 20))
        conn.send(h2.window_update(0, 32 << 20))
        stream, received, frames = None, 0, 0
        while True:
            f = await conn.next()
            if f.kind == h2.SETTINGS and not f.flags & h2.ACK:
                conn.send(h2.settings(ack=True))
            if f.kind == h2.HEADERS:
                stream = f.stream
            if f.kind == h2.DATA:
                received += len(f.payload)
                if f.flags & h2.END_STREAM:
                    break
                frames += 1
                if frames % 16 == 0:
                    await asyncio.sleep(0.1)  # 256 KiB of 16 KiB frames
        assert stream is not None
        conn.respond(stream, str(received).encode())
        await asyncio.sleep(60)

    async with h2.serve_h2(script) as server:
        transport = Transport(cleartext_http2=True)
        async with Client(timeout=60, stall_timeout=2, transport=transport) as api:
            response = await api.post(server.base + "/up", content=b"x" * _UPLOAD)
            assert response.content == str(_UPLOAD).encode()


# -- deadlines fire on time, not at the next 1 s tick ----------------------------


async def _silent(
    raw: Raw, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    await reader.read(65536)
    await asyncio.sleep(60)


@pytest.mark.parametrize("timeout", [0.2, 1.5, 2.7])
async def test_timeout_fires_on_time(timeout: float) -> None:
    """5.10.0: `Client(timeout=0.2)` fired at 1.0 s, on the loop's tick."""
    loop = asyncio.get_running_loop()
    async with serve_raw(_silent) as raw, Client(timeout=timeout) as api:
        started = loop.time()
        with pytest.raises(TimeoutError, match="No complete response"):
            await api.get(raw.base + "/")
        assert timeout - 1e-6 <= loop.time() - started < timeout + 0.05


async def test_stall_timeout_fires_on_time() -> None:
    loop = asyncio.get_running_loop()
    async with (
        serve_raw(_silent) as raw,
        Client(timeout=None, stall_timeout=0.1) as api,
    ):
        started = loop.time()
        with pytest.raises(TimeoutError, match="stall_timeout"):
            await api.get(raw.base + "/")
        assert 0.1 - 1e-6 <= loop.time() - started < 0.15


async def test_stall_timeout_on_time_after_progress() -> None:
    """Bytes every 0.3 s, then none: the gap is cut 0.5 s after the last byte."""

    async def trickle(
        raw: Raw, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        await reader.read(65536)
        writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: 100\r\n\r\n")
        for _ in range(5):
            await asyncio.sleep(0.3)
            writer.write(b"x")
        await asyncio.sleep(60)

    loop = asyncio.get_running_loop()
    async with (
        serve_raw(trickle) as raw,
        Client(timeout=None, stall_timeout=0.5) as api,
    ):
        started = loop.time()
        with pytest.raises(TimeoutError, match="stall_timeout"):
            await api.get(raw.base + "/")
        assert 2.0 - 1e-6 <= loop.time() - started < 2.05


async def test_connect_timeout_fires_on_time() -> None:
    from stario_cython.client import Deadline
    from stario_cython.protocol import Connections

    loop = asyncio.get_running_loop()
    connections = Connections()
    deadline = Deadline(0.0, 0.0, loop)
    connections.watch(deadline, loop)
    deadline.task = asyncio.current_task()
    started = loop.time()
    deadline.connect_at = started + 0.3
    try:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.sleep(5)
    finally:
        asyncio.current_task().uncancel()  # type: ignore[union-attr]
        connections.unwatch(deadline)
    assert deadline.fired == 3  # FIRED_CONNECT
    assert 0.3 - 1e-6 <= loop.time() - started < 0.35


async def test_a_long_deadline_costs_no_timer_until_its_last_second() -> None:
    from stario_cython.client import Deadline
    from stario_cython.protocol import Connections

    loop = asyncio.get_running_loop()
    scheduled = loop._scheduled  # type: ignore[attr-defined]
    connections = Connections()
    before = len(scheduled)
    far = Deadline(loop.time() + 30, 0.0, loop)
    connections.watch(far, loop)
    assert len(scheduled) == before + 1  # the tick only
    near = Deadline(loop.time() + 0.2, 0.0, loop)
    connections.watch(near, loop)
    assert len(scheduled) == before + 2  # the tick and the near deadline's timer
    connections.unwatch(near)
    connections.unwatch(far)
    assert sum(1 for h in scheduled if not h.cancelled()) == before
