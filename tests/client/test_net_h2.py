"""HTTP/2 on the network transport: a real Stario server, and hostile peers.

The Stario server speaks HTTP/2 over TLS when ALPN picks `h2`, and in
cleartext when a client opens with the preface (`cleartext_http2=True`).
The hostile peers are raw frames (`tests/client/h2peer.py`). Every response
is tagged with its request's id; every test leaves no socket, task or tick
entry (`no_leaks`). The clock is virtual, the sockets real.
"""

from __future__ import annotations

import asyncio
import gc
import tracemalloc
import warnings
from collections.abc import AsyncIterator
from typing import Any

import pytest

from stario import App, Context, Route, Writer
from stario.http.client import (
    Client,
    ClientError,
    ConnectError,
    ProtocolError,
    ResponseTooLarge,
    Transport,
)
from stario.http.compression import CompressionConfig
from stario_cython.protocol import loop_connections
from tests.client import h2peer as h2
from tests.client.h2peer import Conn, H2Server, serve_h2
from tests.client.net import (
    TIMER_SLACK,
    Certs,
    Served,
    connect_proxy,
    serve_app,
    serve_raw,
    settle,
)

pytestmark = pytest.mark.usefixtures("no_leaks")


def tag_app() -> App:
    app = App()

    async def tag(c: Context, w: Writer) -> None:
        body = await c.req.body()
        w.json(
            {
                "id": c.req.query.get("id"),
                "method": c.req.method,
                "version": c.req.protocol_version,
                "body": body.decode(),
                "cookie": c.req.headers.get("cookie"),
                "authority": c.req.headers.get("host"),
            }
        )

    async def big(c: Context, w: Writer) -> None:
        w.text("x" * int(c.req.query.get("n", "100000")))

    async def gone(c: Context, seconds: float) -> bool:
        """Wait `seconds` or until the client left (its stream was reset)."""
        done, _ = await asyncio.wait([c.disconnect], timeout=seconds)
        return bool(done)

    async def slow(c: Context, w: Writer) -> None:
        if not await gone(c, float(c.req.query.get("s", "5"))):
            w.text("late " + (c.req.query.get("id") or ""))

    async def drip(c: Context, w: Writer) -> None:
        w.headers.set("content-type", "text/plain")
        w.write_headers(200)
        for _ in range(int(c.req.query.get("n", "5"))):
            w.write(b"d")
            if await gone(c, float(c.req.query.get("gap", "1"))):
                return
        w.end()

    async def hold(c: Context, w: Writer) -> None:
        w.headers.set("content-type", "text/event-stream")
        w.write_headers(200)
        w.write(b"data: one\n\n")
        await c.disconnect

    async def go(c: Context, w: Writer) -> None:
        w.redirect(
            c.req.query.get("to", "/tag?id=after"), int(c.req.query.get("st", "307"))
        )

    async def set_cookie(c: Context, w: Writer) -> None:
        w.headers.add("set-cookie", "session=s1; Path=/")
        w.text("set")

    for method in ("GET", "POST", "PUT"):
        app.add(Route(f"{method} /tag"), tag)
    app.add(Route("GET /big"), big)
    app.add(Route("GET /slow"), slow)
    app.add(Route("GET /drip"), drip)
    app.add(Route("GET /hold"), hold)
    app.add(Route("GET /go"), go)
    app.add(Route("POST /go"), go)
    app.add(Route("GET /set"), set_cookie)
    return app


@pytest.fixture
async def server() -> AsyncIterator[Served]:
    async with serve_app(tag_app()) as served:
        yield served


def h2c(base: str, **kwargs: Any) -> Client:
    transport_kw = {
        k: kwargs.pop(k)
        for k in list(kwargs)
        if k
        in (
            "ping_after",
            "ping_timeout",
            "max_connections_per_host",
            "idle_connection_timeout",
            "max_header_bytes",
        )
    }
    return Client(
        base_url=base,
        transport=Transport(cleartext_http2=True, **transport_kw),
        **kwargs,
    )


# -- choosing the protocol ---------------------------------------------------------


async def test_cleartext_is_http11_unless_asked(server: Served) -> None:
    async with Client(base_url=server.base) as api:
        r = await api.get("/tag", params={"id": "1"})
        assert r.http_version == "HTTP/1.1"
        assert r.json()["version"] == "1.1"
    async with h2c(server.base) as api:
        r = await api.get("/tag", params={"id": "2"})
        assert r.http_version == "HTTP/2"
        assert r.json()["version"] == "2"
        assert r.json()["authority"] == f"127.0.0.1:{server.port}"


async def test_http2_false_forces_http11_even_with_cleartext_http2(
    server: Served,
) -> None:
    transport = Transport(http2=False, cleartext_http2=True)
    async with Client(base_url=server.base, transport=transport) as api:
        assert (await api.get("/tag")).http_version == "HTTP/1.1"


async def test_tls_alpn_picks_h2_and_http2_false_offers_only_http11(
    certs: Certs,
) -> None:
    async with serve_app(tag_app(), tls=certs.server_context()) as served:
        base = f"https://127.0.0.1:{served.port}"
        async with Client(
            base_url=base, transport=Transport(tls=certs.client_context())
        ) as api:
            r = await api.get("/tag")
            assert r.http_version == "HTTP/2"
            assert r.json()["version"] == "2"
        context = certs.client_context()
        context.set_alpn_protocols(["http/1.1"])
        transport = Transport(tls=context)
        async with Client(base_url=base, transport=transport) as api:
            assert (await api.get("/tag")).http_version == "HTTP/1.1"


async def test_the_default_context_offers_h2_and_http2_false_does_not(
    certs: Certs,
) -> None:
    import ssl

    async with serve_app(tag_app(), tls=certs.server_context()) as served:
        seen = []
        for http2 in (True, False):
            transport = Transport(http2=http2)
            # The default context, with the test CA added (the context object
            # is the transport's own, so this changes nothing of a caller's).
            transport.tls.load_verify_locations(certs.ca)
            async with Client(
                base_url=f"https://127.0.0.1:{served.port}", transport=transport
            ) as api:
                seen.append((await api.get("/tag")).http_version)
        assert seen == ["HTTP/2", "HTTP/1.1"]
        assert isinstance(transport.tls, ssl.SSLContext)


async def test_a_server_that_offers_only_http11_gets_http11(certs: Certs) -> None:
    tls = certs.server_context(alpn=["http/1.1"])
    async with (
        serve_app(tag_app(), tls=tls) as served,
        Client(
            base_url=f"https://127.0.0.1:{served.port}",
            transport=Transport(tls=certs.client_context()),
        ) as api,
    ):
        assert (await api.get("/tag")).http_version == "HTTP/1.1"


async def test_a_context_without_alpn_is_http11(certs: Certs) -> None:
    import ssl

    context = ssl.create_default_context(cafile=certs.ca)
    # A Python built with OpenSSL's own defaults (the CI runner's 3.14.4)
    # leaves the floor at MINIMUM_SUPPORTED, which the transport refuses.
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    async with (
        serve_app(tag_app(), tls=certs.server_context()) as served,
        Client(
            base_url=f"https://127.0.0.1:{served.port}",
            transport=Transport(tls=context),
        ) as api,
    ):
        assert (await api.get("/tag")).http_version == "HTTP/1.1"


async def test_cleartext_http2_has_no_fallback() -> None:
    async def http11_only(raw: Any, reader: asyncio.StreamReader, writer: Any) -> None:
        await reader.read(100)
        writer.write(b"HTTP/1.1 400 Bad Request\r\ncontent-length: 0\r\n\r\n")
        await writer.drain()

    async with serve_raw(http11_only) as raw, h2c(raw.base) as api:
        with pytest.raises(ProtocolError):
            await api.get("/")


async def test_alpn_works_through_a_connect_tunnel(certs: Certs) -> None:
    async with (
        serve_app(tag_app(), tls=certs.server_context()) as served,
        connect_proxy(served.port) as proxy,
    ):
        transport = Transport(tls=certs.client_context(), proxy=proxy.url)
        async with Client(base_url="https://localhost:443", transport=transport) as api:
            rs = await asyncio.gather(
                *(api.get("/tag", params={"id": str(i)}) for i in range(10))
            )
        assert [r.json()["id"] for r in rs] == [str(i) for i in range(10)]
        assert {r.http_version for r in rs} == {"HTTP/2"}
        assert len(proxy.heads) == 1
        assert proxy.heads[0].startswith(b"CONNECT ")
        assert served.accepted == 1


# -- multiplexing --------------------------------------------------------------------


async def test_concurrent_requests_share_one_connection_and_get_their_own_answers(
    server: Served,
) -> None:
    async with h2c(server.base) as api:
        rs = await asyncio.gather(
            *(
                api.post("/tag", params={"id": str(i)}, content=f"body-{i}".encode())
                for i in range(100)
            )
        )
        for i, r in enumerate(rs):
            assert r.json()["id"] == str(i)
            assert r.json()["body"] == f"body-{i}"
        assert server.accepted == 1
        more = await asyncio.gather(
            *(api.get("/tag", params={"id": "x"}) for _ in range(20))
        )
        assert all(r.status_code == 200 for r in more)
        assert server.accepted == 1
        assert "connections=1" in repr(api)


async def test_concurrent_first_requests_make_one_dial(certs: Certs) -> None:
    async with (
        serve_app(tag_app(), tls=certs.server_context()) as served,
        Client(
            base_url=f"https://127.0.0.1:{served.port}",
            transport=Transport(tls=certs.client_context()),
        ) as api,
    ):
        rs = await asyncio.gather(
            *(api.get("/tag", params={"id": str(i)}) for i in range(30))
        )
        assert [r.json()["id"] for r in rs] == [str(i) for i in range(30)]
        assert served.accepted == 1


async def test_concurrent_first_requests_to_an_http11_origin_each_get_a_connection(
    certs: Certs,
) -> None:
    tls = certs.server_context(alpn=["http/1.1"])
    async with (
        serve_app(tag_app(), tls=tls) as served,
        Client(
            base_url=f"https://127.0.0.1:{served.port}",
            transport=Transport(tls=certs.client_context()),
        ) as api,
    ):
        rs = await asyncio.gather(*(api.get("/slow?s=0.5") for _ in range(4)))
        assert all(r.status_code == 200 for r in rs)
        assert served.accepted == 4


def _limited(limit: int, answered: list[int]) -> h2.Script:
    async def script(server: H2Server, conn: Conn) -> None:
        await conn.preface((h2.S_MAX_CONCURRENT, limit))
        while True:
            stream, body = await conn.request()
            answered.append(server.connections)
            await asyncio.sleep(0.5)
            conn.respond(stream, body)

    return script


async def test_a_second_connection_opens_at_the_servers_stream_limit() -> None:
    answered: list[int] = []
    async with serve_h2(_limited(1, answered)) as srv, h2c(srv.base) as api:
        rs = await asyncio.gather(
            *(api.post("/", content=str(i).encode()) for i in range(3))
        )
        assert [r.text for r in rs] == ["0", "1", "2"]
        assert srv.connections == 3


async def test_max_connections_per_host_bounds_http2_connections_and_requests_wait() -> (
    None
):
    answered: list[int] = []
    async with (
        serve_h2(_limited(1, answered)) as srv,
        h2c(srv.base, max_connections_per_host=1) as api,
    ):
        rs = await asyncio.gather(
            *(api.post("/", content=str(i).encode()) for i in range(3))
        )
        assert [r.text for r in rs] == ["0", "1", "2"]
        assert srv.connections == 1


async def test_a_server_that_allows_no_stream_fails_clearly() -> None:
    async def script(server: H2Server, conn: Conn) -> None:
        await conn.preface((h2.S_MAX_CONCURRENT, 0))
        while True:
            f = await conn.next()
            if f.kind == h2.HEADERS:
                conn.send(h2.rst(f.stream, h2.CODES["REFUSED_STREAM"]))
            elif f.kind == h2.SETTINGS and not f.flags & h2.ACK:
                conn.send(h2.settings(ack=True))

    async with serve_h2(script) as srv, h2c(srv.base) as api:
        with pytest.raises(ProtocolError, match=r"REFUSED_STREAM|MAX_CONCURRENT"):
            await api.get("/")
        assert srv.connections <= 2


# -- flow control and memory -----------------------------------------------------------


async def test_a_large_body_is_not_throttled_either_way(server: Served) -> None:
    async with h2c(server.base) as api:
        r = await api.get("/big", params={"n": str(8 * 1024 * 1024)})
        assert len(r.content) == 8 * 1024 * 1024
        payload = b"u" * (6 * 1024 * 1024)
        r = await api.post("/tag", content=payload)
        assert len(r.json()["body"]) == len(payload)


def honest(total: int, log: dict[str, int]) -> h2.Script:
    """A server that sends `total` body bytes as fast as flow control allows, no faster.

    Its own memory stays at one 16 KiB piece, so tracemalloc measures the client.
    """

    async def script(server: H2Server, conn: Conn) -> None:
        import struct

        await conn.reader.readexactly(len(h2.PREFACE))
        conn.send(h2.settings())
        credit = {0: 65535}
        initial = [65535]
        changed = asyncio.Event()
        requests: asyncio.Queue[int] = asyncio.Queue()

        async def read() -> None:
            while True:
                f = await conn.next()
                if f.kind == h2.SETTINGS and not f.flags & h2.ACK:
                    for i in range(0, len(f.payload), 6):
                        key, value = struct.unpack(">HI", f.payload[i : i + 6])
                        if key == h2.S_INITIAL_WINDOW:
                            initial[0] = value
                    conn.send(h2.settings(ack=True))
                elif f.kind == h2.WINDOW_UPDATE:
                    if f.stream == 0 or f.stream in credit:
                        credit[f.stream] += struct.unpack(">I", f.payload)[0]
                        changed.set()
                elif f.kind == h2.HEADERS:
                    credit[f.stream] = initial[0]
                    await requests.put(f.stream)
                elif f.kind == h2.RST_STREAM:
                    credit.pop(f.stream, None)
                    log["reset"] = 1
                    changed.set()

        reader = asyncio.ensure_future(read())
        try:
            stream = await requests.get()
            conn.send(h2.headers(stream, h2.response_block(200)))
            piece = b"x" * 16384
            sent = 0
            while sent < total and stream in credit:
                n = min(len(piece), credit[stream], credit[0], total - sent)
                if n <= 0:
                    changed.clear()
                    await changed.wait()
                    continue
                conn.send(h2.data(stream, piece[:n], end=sent + n == total))
                credit[stream] -= n
                credit[0] -= n
                sent += n
                log["sent"] = sent
                await conn.writer.drain()
            await reader
        finally:
            reader.cancel()

    return script


async def test_a_stream_nobody_reads_holds_its_window_not_the_body() -> None:
    log: dict[str, int] = {}
    async with serve_h2(honest(30 * 1024 * 1024, log)) as srv, h2c(srv.base) as api:
        tracemalloc.start()
        try:
            async with api.stream("GET", "/") as r:
                await settle(10)  # the server sends what the window allows
                held = tracemalloc.get_traced_memory()[0]
                stream = r._body.stream  # type: ignore[union-attr]
                assert stream.buffered == log["sent"] == 1024 * 1024
                # Reading frees the window (acknowledged by half windows); the
                # server goes on.
                taken = 0
                async for piece in r.iter_bytes():
                    taken += len(piece)
                    if taken >= 600_000:
                        break
                await settle(4)
                assert log["sent"] > 1024 * 1024
        finally:
            tracemalloc.stop()
        assert held < 2 * 1024 * 1024
        await settle(2)
        assert log.get("reset") == 1  # leaving the block reset the stream


async def test_max_response_bytes_bounds_memory_over_http2() -> None:
    log: dict[str, int] = {}
    async with (
        serve_h2(honest(20 * 1024 * 1024, log)) as srv,
        h2c(srv.base, max_response_bytes=100_000) as api,
    ):
        tracemalloc.start()
        try:
            with pytest.raises(ResponseTooLarge):
                await api.get("/")
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        assert peak < 3 * 1024 * 1024
        assert log["sent"] <= 2 * 1024 * 1024


async def test_compressed_bodies_are_decoded_over_http2() -> None:
    async with (
        serve_app(tag_app(), compression=CompressionConfig(min_size=10)) as served,
        h2c(served.base) as api,
    ):
        for coding in ("gzip", "br", "zstd"):
            r = await api.get(
                "/big", params={"n": "300000"}, headers={"accept-encoding": coding}
            )
            assert r.decoded_from == coding
            assert "content-encoding" not in r.headers
            assert r.text == "x" * 300000


async def test_connection_specific_headers_are_left_out(server: Served) -> None:
    async with h2c(server.base) as api:
        r = await api.get(
            "/tag", headers={"connection": "close", "keep-alive": "5", "te": "gzip"}
        )
        assert r.status_code == 200  # the server refuses a stream that has them


# -- GOAWAY, resets, retries ---------------------------------------------------------


async def test_goaway_above_the_last_id_is_retried_on_a_new_connection_any_method() -> (
    None
):
    async def script(server: H2Server, conn: Conn) -> None:
        await conn.preface()
        stream, body = await conn.request()
        if server.connections == 1:
            conn.send(h2.goaway(0, 0, b"restarting"))
            await conn.until(h2.GOAWAY)  # the client's own, as it closes
            return
        conn.respond(stream, b"second:" + body)
        await conn.until(h2.GOAWAY)

    async with serve_h2(script) as srv, h2c(srv.base) as api:
        r = await api.post("/", content=b"once")
        assert r.text == "second:once"
        assert srv.connections == 2


async def test_goaway_is_retried_once_only() -> None:
    async def script(server: H2Server, conn: Conn) -> None:
        await conn.preface()
        await conn.request()
        conn.send(h2.goaway(0))
        await conn.until(h2.GOAWAY)

    async with serve_h2(script) as srv, h2c(srv.base) as api:
        with pytest.raises(ProtocolError, match="GOAWAY"):
            await api.get("/")
        assert srv.connections == 2


async def test_a_streamed_body_is_not_retried() -> None:
    async def script(server: H2Server, conn: Conn) -> None:
        await conn.preface()
        await conn.request()
        conn.send(h2.goaway(0))
        await conn.until(h2.GOAWAY)

    async def body() -> AsyncIterator[bytes]:
        yield b"a"

    async with serve_h2(script) as srv, h2c(srv.base) as api:
        with pytest.raises(ProtocolError, match="GOAWAY"):
            await api.post("/", content=body())
        assert srv.connections == 1


async def test_refused_stream_is_retried_once() -> None:
    refusals = {b"once": 1, b"twice": 2}
    seen: list[bytes] = []

    async def script(server: H2Server, conn: Conn) -> None:
        await conn.preface()
        while True:
            stream, body = await conn.request()
            seen.append(body)
            if refusals.get(body, 0) > 0:
                refusals[body] -= 1
                conn.send(h2.rst(stream, h2.CODES["REFUSED_STREAM"]))
            else:
                conn.respond(stream, b"ok:" + body)

    async with serve_h2(script) as srv, h2c(srv.base) as api:
        assert (await api.put("/", content=b"once")).text == "ok:once"
        with pytest.raises(ProtocolError, match="REFUSED_STREAM"):
            await api.post("/", content=b"twice")
        assert seen == [b"once", b"once", b"twice", b"twice"]  # no third try
        assert srv.connections == 1


async def test_any_other_reset_fails_that_request_only() -> None:
    async def script(server: H2Server, conn: Conn) -> None:
        await conn.preface()
        while True:
            stream, body = await conn.request()
            if body == b"reset":
                conn.send(h2.rst(stream, h2.CODES["INTERNAL_ERROR"]))
            else:
                conn.respond(stream, body)

    async with serve_h2(script) as srv, h2c(srv.base) as api:
        results = await asyncio.gather(
            api.post("/", content=b"a"),
            api.post("/", content=b"reset"),
            api.post("/", content=b"b"),
            return_exceptions=True,
        )
        assert [getattr(r, "text", None) for r in results] == ["a", None, "b"]
        assert isinstance(results[1], ProtocolError)
        assert "INTERNAL_ERROR" in str(results[1])
        assert (await api.post("/", content=b"c")).text == "c"
        assert srv.connections == 1


async def test_a_connection_error_fails_every_stream_with_a_clear_error() -> None:
    async def script(server: H2Server, conn: Conn) -> None:
        await conn.preface()
        await conn.request()
        await conn.request()
        conn.send(h2.frame(h2.DATA, 0, 0, b"bad"))  # DATA on stream 0
        await asyncio.sleep(5)

    async with serve_h2(script) as srv, h2c(srv.base) as api:
        # POSTs: a GET on the reused connection would be retried (Go's rule).
        results = await asyncio.gather(
            api.post("/", content=b"1"),
            api.post("/", content=b"2"),
            return_exceptions=True,
        )
        assert srv.connections == 1
        for result in results:
            assert isinstance(result, ProtocolError)
            assert "PROTOCOL_ERROR" in str(result), str(result)


async def test_a_reused_connection_that_dies_before_any_byte_retries_a_get() -> None:
    async def script(server: H2Server, conn: Conn) -> None:
        await conn.preface()
        stream, _body = await conn.request()
        conn.respond(stream, b"first")
        if server.connections == 1:
            await conn.request()
            return  # drop the connection with the second request unanswered
        await conn.until(h2.GOAWAY)

    async with serve_h2(script) as srv, h2c(srv.base) as api:
        assert (await api.get("/")).text == "first"
        assert (await api.get("/")).text == "first"
        assert srv.connections == 2


# -- pings -------------------------------------------------------------------------------


async def test_a_silent_connection_is_pinged_and_closed() -> None:
    async def script(server: H2Server, conn: Conn) -> None:
        await conn.preface()
        stream, _ = await conn.request()
        conn.send(h2.headers(stream, h2.status()))
        await asyncio.sleep(3600)  # silent: no data, no PING answer

    async with (
        serve_h2(script) as srv,
        h2c(srv.base, ping_after=15.0, ping_timeout=10.0) as api,
    ):
        loop = asyncio.get_running_loop()
        started = loop.time()
        async with api.stream("GET", "/", timeout=None) as r:
            with pytest.raises(ProtocolError, match="PING"):
                await r.body()
        took = loop.time() - started
        assert 25.0 - TIMER_SLACK <= took <= 27.5


async def test_pings_answered_keep_a_quiet_stream_open() -> None:
    async def script(server: H2Server, conn: Conn) -> None:
        await conn.preface()
        stream, _ = await conn.request()
        conn.send(h2.headers(stream, h2.status()))
        for _ in range(3):
            f = await conn.until(h2.PING)
            conn.send(h2.ping(f.payload, ack=True))
        conn.send(h2.data(stream, b"done", end=True))
        await conn.until(h2.GOAWAY)

    async with (
        serve_h2(script) as srv,
        h2c(srv.base, ping_after=5.0, ping_timeout=5.0) as api,
        api.stream("GET", "/", timeout=None) as r,
    ):
        assert await r.body() == b"done"


# -- ending a stream: cancel, deadlines, the unread rule, the finalizer ------------


async def test_cancelling_at_every_await_point_resets_the_stream_only(
    server: Served,
) -> None:
    async def upload() -> AsyncIterator[bytes]:
        yield b"start"
        await asyncio.sleep(3600)

    async with h2c(server.base) as api:
        # Waiting for the head.
        task = asyncio.ensure_future(api.get("/slow", params={"s": "3600"}))
        await settle(2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # Sending the body.
        task = asyncio.ensure_future(api.post("/tag", content=upload()))
        await settle(2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        # Reading the body.
        async def read() -> None:
            async with api.stream("GET", "/drip", params={"n": "100", "gap": "1"}) as r:
                async for _ in r.iter_bytes():
                    pass

        task = asyncio.ensure_future(read())
        await asyncio.sleep(3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (await api.get("/tag", params={"id": "after"})).json()["id"] == "after"
        assert server.accepted == 1
        await settle(2)
        assert "connections=1 idle=1" in repr(api)


async def test_a_deadline_resets_the_stream_and_keeps_the_connection(
    server: Served,
) -> None:
    async with h2c(server.base) as api:
        loop = asyncio.get_running_loop()
        started = loop.time()
        with pytest.raises(TimeoutError):
            await api.get("/slow", params={"s": "3600"}, timeout=5.0)
        assert 5.0 - TIMER_SLACK <= loop.time() - started <= 6.5
        assert (await api.get("/tag", params={"id": "next"})).json()["id"] == "next"
        assert server.accepted == 1


async def test_the_idle_timeout_is_per_stream(server: Served) -> None:
    """Bytes for one stream do not keep another, silent one alive."""
    async with h2c(server.base) as api:

        async def busy() -> int:
            async with api.stream(
                "GET", "/drip", params={"n": "12", "gap": "1"}, stall_timeout=4.0
            ) as r:
                return len(await r.body())

        async def silent() -> None:
            async with api.stream(
                "GET", "/drip", params={"n": "2", "gap": "100"}, stall_timeout=4.0
            ) as r:
                await r.body()

        results = await asyncio.gather(busy(), silent(), return_exceptions=True)
        assert results[0] == 12
        assert isinstance(results[1], TimeoutError)
        assert "stall_timeout" in str(results[1])
        assert server.accepted == 1


async def test_the_idle_timeout_cuts_a_stalled_body(server: Served) -> None:
    async with h2c(server.base) as api:
        async with api.stream(
            "GET", "/drip", params={"n": "3", "gap": "100"}, stall_timeout=5.0
        ) as r:
            with pytest.raises(TimeoutError, match="stall_timeout"):
                await r.body()
        assert (await api.get("/tag")).status_code == 200
        assert server.accepted == 1


async def test_a_zero_window_upload_is_cut_by_its_deadline() -> None:
    async def script(server: H2Server, conn: Conn) -> None:
        await conn.preface((h2.S_INITIAL_WINDOW, 0))
        await asyncio.sleep(3600)

    async with serve_h2(script) as srv, h2c(srv.base) as api:
        with pytest.raises(TimeoutError):
            await api.post("/", content=b"x" * 100_000, timeout=3.0)


async def test_the_tick_ends_an_http2_response_nobody_closes(server: Served) -> None:
    async with h2c(server.base) as api:
        r = await api.send(api.build_request("GET", "/hold", timeout=5.0))
        assert r.status_code == 200
        await asyncio.sleep(7)
        assert (
            loop_connections(asyncio.get_running_loop()).watched == 1
        )  # the connection
        with pytest.raises(TimeoutError, match="deadline"):
            await r.body()
        assert (await api.get("/tag")).status_code == 200
        assert server.accepted == 1


async def test_an_unread_http2_response_is_reset_after_idle_connection_timeout(
    server: Served,
) -> None:
    transport = Transport(cleartext_http2=True, idle_connection_timeout=30.0)
    async with Client(base_url=server.base, transport=transport, timeout=None) as api:
        r = await api.send(api.build_request("GET", "/hold", timeout=None))
        await asyncio.sleep(25)
        assert not r._body.stream.closed  # type: ignore[union-attr]
        await asyncio.sleep(10)
        assert r._body.stream.closed  # type: ignore[union-attr]
        with pytest.raises(TimeoutError, match="never read"):
            await r.body()
        assert (await api.get("/tag")).status_code == 200
        assert server.accepted == 1


async def test_a_slowly_read_http2_stream_is_not_cut_by_the_unread_rule(
    server: Served,
) -> None:
    transport = Transport(cleartext_http2=True, idle_connection_timeout=5.0)
    async with (
        Client(base_url=server.base, transport=transport, timeout=None) as api,
        api.stream("GET", "/drip", params={"n": "12", "gap": "1"}) as r,
    ):
        assert len(await r.body()) == 12


async def test_a_dropped_http2_response_is_finalized_and_the_connection_stays(
    server: Served,
) -> None:
    async with h2c(server.base) as api:
        r = await api.send(api.build_request("GET", "/hold"))
        stream = r._body.stream  # type: ignore[union-attr]
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            del r
            gc.collect()
        assert any(issubclass(w.category, ResourceWarning) for w in caught)
        assert stream.reset_sent
        assert (await api.get("/tag")).status_code == 200
        assert server.accepted == 1


async def test_closing_the_transport_fails_running_http2_requests_clearly(
    server: Served,
) -> None:
    transport = Transport(cleartext_http2=True)
    api = Client(base_url=server.base, transport=transport)
    task = asyncio.ensure_future(api.get("/slow", params={"s": "3600"}))
    await settle(3)
    await transport.aclose()
    with pytest.raises(ProtocolError, match="transport was closed"):
        await task
    with pytest.raises(ClientError, match="closed"):
        await api.get("/tag")


# -- redirects and cookies over HTTP/2 --------------------------------------------


async def test_redirects_and_cookies_over_http2(server: Served) -> None:
    async with h2c(server.base, follow_redirects=True, cookies=True) as api:
        assert (await api.get("/set")).text == "set"
        r = await api.post("/go", params={"st": "303"}, content=b"x")
        assert r.json()["id"] == "after"
        assert r.json()["method"] == "GET"
        assert r.json()["cookie"] == "session=s1"
        assert [h.status_code for h in r.history] == [303]
        assert r.http_version == "HTTP/2"
        r = await api.post("/go", params={"st": "307"}, content=b"again")
        assert r.json()["method"] == "POST"
        assert r.json()["body"] == "again"
        assert server.accepted == 1


async def test_a_refused_connection_is_a_connect_error_over_http2() -> None:
    from tests.client.net import free_port

    async with h2c(f"http://127.0.0.1:{free_port()}") as api:
        with pytest.raises(ConnectError):
            await api.get("/")


async def _silent(raw: Any, reader: asyncio.StreamReader, writer: Any) -> None:
    await reader.read()  # accepts the preface, never answers


async def test_connect_timeout_covers_waiting_for_the_first_settings() -> None:
    """Until the server's first SETTINGS the connection is still being made."""
    async with serve_raw(_silent) as raw:
        transport = Transport(cleartext_http2=True, connect_timeout=1.0)
        async with Client(base_url=raw.base, transport=transport, timeout=None) as api:
            loop = asyncio.get_running_loop()
            started = loop.time()
            with pytest.raises(
                ConnectError, match="no HTTP/2 SETTINGS within connect_timeout"
            ):
                await api.get("/")
            took = loop.time() - started
            assert 1.0 - TIMER_SLACK <= took <= 2.5


async def test_connect_timeout_covers_the_first_settings_over_tls(certs: Certs) -> None:
    """TLS done and h2 chosen by ALPN, then silence: the same rule."""
    writers: list[asyncio.StreamWriter] = []

    async def handshake_then_silence(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        writers.append(writer)
        await reader.read()

    server = await asyncio.start_server(
        handshake_then_silence, "127.0.0.1", 0, ssl=certs.server_context(alpn=["h2"])
    )
    port = server.sockets[0].getsockname()[1]
    try:
        transport = Transport(tls=certs.client_context(), connect_timeout=1.0)
        async with Client(
            base_url=f"https://127.0.0.1:{port}", transport=transport, timeout=None
        ) as api:
            with pytest.raises(ConnectError, match="SETTINGS"):
                await api.get("/")
    finally:
        server.close()
        for writer in writers:
            writer.transport.abort()
        await settle(2)
        await server.wait_closed()


async def test_leaving_a_stream_early_resets_it_and_the_handler_finishes() -> None:
    """5.10: the client's RST_STREAM is a signal to the server, not a
    cancel. The connection stays, and a handler that polls
    `c.disconnected` runs its code after the loop, as on HTTP/1.1."""
    events: list[str] = []
    app = App()

    async def poll(c: Context, w: Writer) -> None:
        w.headers.set("content-type", "text/event-stream")
        w.write_headers(200)
        w.write(b"data: one\n\n")
        while not c.disconnected:
            await asyncio.sleep(0.01)
            w.write(b"data: more\n\n")
        events.append("after loop")

    async def ok(_c: Context, w: Writer) -> None:
        w.text("ok")

    app.add(Route("GET /poll"), poll)
    app.add(Route("GET /ok"), ok)
    async with serve_app(app) as served, h2c(served.base) as api:
        async with api.stream("GET", "/poll") as r:
            assert r.http_version == "HTTP/2"
            async for chunk in r.iter_bytes():
                assert chunk.startswith(b"data: one")
                break
        async with asyncio.timeout(2):
            while not events:
                await asyncio.sleep(0.01)
        assert events == ["after loop"]
        # Same connection: the reset ended the stream only.
        assert (await api.get("/ok")).text == "ok"
        assert served.accepted == 1


@pytest.mark.parametrize("read", ["body", "stream", "late"])
async def test_a_3_mib_upload_over_a_socket_is_read_whole(read: str) -> None:
    """The socket twin of the in-memory tests in test_testing_h2.py: past the
    server's 1 MiB stream window, by `body()` and `stream()`, also when the
    handler awaits before it reads."""
    size = 3 * 1024 * 1024
    app = App()

    async def up(c: Context, w: Writer) -> None:
        if read == "late":
            await asyncio.sleep(0.01)
        if read == "stream":
            n = 0
            async for piece in c.req.stream(max_chunk=300_000):
                n += len(piece)
        else:
            n = len(await c.req.body())
        w.text(str(n))

    app.add(Route("POST /up"), up)
    async with serve_app(app) as served, h2c(served.base, timeout=5) as api:
        r = await api.post("/up", content=b"n" * size)
        assert r.http_version == "HTTP/2"
        assert r.text == str(size)
        r = await api.post("/up", json={"x": "j" * size})
        assert r.text == str(size + len('{"x":""}'))
