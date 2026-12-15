"""`TestClient(http2=True)`: the app's HTTP/2 path, in memory.

Default stays HTTP/1.1. With `http2=True` each request opens an in-memory
connection with the HTTP/2 preface (prior knowledge), so the server's
nghttp2 session, stream dispatch and flow control run, and a test reads
what an HTTP/2 browser would get.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator

import pytest

from stario import App, Context, Route, Writer
from stario.cookies import set_cookie
from stario.forms import read_form
from stario.http.client import AppTransport, Client
from stario.testing import TestClient


def app() -> App:
    a = App()

    async def version(c: Context, w: Writer) -> None:
        body = await c.req.body()
        w.json(
            {
                "version": c.req.protocol_version,
                "host": c.req.headers.get("host"),
                "body": len(body),
                "cookie": c.req.headers.get("cookie"),
            }
        )

    async def big(c: Context, w: Writer) -> None:
        w.text("y" * int(c.req.query.get("n", "1000")))

    async def live(c: Context, w: Writer) -> None:
        w.headers.set("content-type", "text/event-stream")
        w.write_headers(200)
        w.write(b"data: one\n\n")
        await c.disconnect
        events.append("disconnected")

    async def slow(_c: Context, w: Writer) -> None:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            events.append("cancelled")
            raise
        w.text("late")

    async def login(_c: Context, w: Writer) -> None:
        set_cookie(w, "session", "abc")
        w.redirect("/v", 303)

    events: list[str] = []
    a.state = events  # type: ignore[attr-defined]
    for method in ("GET", "POST"):
        a.add(Route(f"{method} /v"), version)
    a.add(Route("GET /big"), big)
    a.add(Route("GET /live"), live)
    a.add(Route("GET /slow"), slow)
    a.add(Route("POST /login"), login)
    return a


async def test_default_is_http11_and_http2_true_runs_the_http2_path() -> None:
    # STARIO_TEST_HTTP2 flips the default for the whole suite: the default
    # is checked only without it.
    http2_suite = os.environ.get("STARIO_TEST_HTTP2", "") not in {"", "0"}
    client = TestClient(app(), http2=False) if http2_suite else TestClient(app())
    async with client:
        r = await client.get("/v")
        assert r.http_version == "HTTP/1.1"
        assert r.json()["version"] == "1.1"
    async with TestClient(app(), http2=True) as client:
        r = await client.get("/v")
        assert r.http_version == "HTTP/2"
        assert r.json()["version"] == "2"
        span = client.tracer.get_span(r.span_id)
        assert span is not None
        assert span.attributes["request.path"] == "/v"
    assert not client.tracer.has_open_spans()


async def test_a_host_header_becomes_the_authority() -> None:
    async with TestClient(app(), http2=True) as client:
        r = await client.get("/v", headers={"host": "tenant.example.com"})
        assert r.json()["host"] == "tenant.example.com"
        assert r.request.headers.get("host") == "tenant.example.com"


async def test_bodies_both_ways_and_an_async_upload() -> None:
    async def upload() -> AsyncIterator[bytes]:
        for _ in range(40):
            yield b"z" * 50_000

    async with TestClient(app(), http2=True) as client:
        r = await client.get("/big", params={"n": str(3 * 1024 * 1024)})
        assert len(r.content) == 3 * 1024 * 1024
        r = await client.post("/v", content=b"q" * 2_000_000)
        assert r.json()["body"] == 2_000_000
    transport = AppTransport(app(), http2=True)
    async with Client(base_url="http://app", transport=transport) as api:
        r = await api.post("/v", content=upload())
        assert r.json()["body"] == 2_000_000
        assert r.http_version == "HTTP/2"


async def test_leaving_a_stream_hangs_up_and_the_handler_sees_it() -> None:
    a = app()
    async with TestClient(a, http2=True) as client:
        async with client.stream("GET", "/live") as s:
            assert await anext(s.iter_events()) == {"data": "one"}
            assert not s.disconnected
        assert s.disconnected
    assert a.state == ["disconnected"]  # type: ignore[attr-defined]


async def test_a_timeout_cancels_the_handler() -> None:
    a = app()
    async with TestClient(a, http2=True) as client:
        with pytest.raises(TimeoutError):
            await client.get("/slow", timeout=1.0)
    assert a.state == ["cancelled"]  # type: ignore[attr-defined]


async def test_redirects_and_cookies() -> None:
    async with TestClient(app(), http2=True) as client:
        r = await client.post("/login", content=b"x")
        assert r.json()["cookie"] == "session=abc"
        assert [h.status_code for h in r.history] == [303]
        assert r.http_version == "HTTP/2"


def _polling_app(events: list[str]) -> App:
    a = App()

    async def poll(c: Context, w: Writer) -> None:
        w.headers.set("content-type", "text/event-stream")
        w.write_headers(200)
        w.write(b"data: one\n\n")
        while not c.disconnected:
            await asyncio.sleep(0.01)
            w.write(b"data: more\n\n")
        events.append("after loop")

    a.add(Route("GET /poll"), poll)
    return a


async def test_leaving_a_stream_early_lets_the_handler_finish() -> None:
    """A handler that polls `c.disconnected` runs its code after the loop.
    In memory each request has its own connection, so leaving the block ends
    it; the reset of a stream on a shared connection is in test_net_h2.py."""
    events: list[str] = []
    async with TestClient(_polling_app(events), http2=True) as client:
        async with client.stream("GET", "/poll") as s:
            assert await anext(s.iter_events()) == {"data": "one"}
        async with asyncio.timeout(2):
            while not events:
                await asyncio.sleep(0.01)
    assert events == ["after loop"]

    events.clear()
    transport = AppTransport(_polling_app(events), http2=True)
    async with Client(base_url="http://app", transport=transport) as api:
        async with api.stream("GET", "/poll") as r:
            assert r.http_version == "HTTP/2"
            async for chunk in r.iter_bytes():
                assert chunk.startswith(b"data: one")
                break
        async with asyncio.timeout(2):
            while not events:
                await asyncio.sleep(0.01)
    assert events == ["after loop"]


# -- request bodies past the windows ----------------------------------------
#
# The in-memory pair answers inside a write: the WINDOW_UPDATE a reading
# handler sends brings the next MiB of DATA before its read starts to wait.
# A read that waited anyway never woke, so a body past the server's 1 MiB
# stream window plus one more MiB hung until the client's deadline.

_BIG = 3 * 1024 * 1024


def _size_app() -> App:
    a = App()

    async def body(c: Context, w: Writer) -> None:
        w.text(str(len(await c.req.body())))

    async def stream(c: Context, w: Writer) -> None:
        chunk = c.req.query.get("chunk")
        n = 0
        async for piece in c.req.stream(max_chunk=int(chunk) if chunk else None):
            n += len(piece)
        w.text(str(n))

    async def form(c: Context, w: Writer) -> None:
        with await read_form(c.req) as data:
            photo = data.file("f")
            assert photo is not None
            w.text(str(photo.size))

    async def late(c: Context, w: Writer) -> None:
        # Awaits first (auth, a lookup), so the body has stopped at its
        # window and the connection is paused when the read starts.
        await asyncio.sleep(0.01)
        if c.req.query.get("chunk"):
            await stream(c, w)
        else:
            await body(c, w)

    a.add(Route("POST /body"), body)
    a.add(Route("POST /stream"), stream)
    a.add(Route("POST /form"), form)
    a.add(Route("POST /late"), late)
    return a


async def _pieces(n: int, size: int = 50_000) -> AsyncIterator[bytes]:
    while n > 0:
        yield b"s" * min(size, n)
        n -= size


@pytest.mark.parametrize("http2", [False, True], ids=["h1", "h2"])
@pytest.mark.parametrize("path", ["/body", "/stream"])
async def test_a_3_mib_json_body_is_read_whole(http2: bool, path: str) -> None:
    transport = AppTransport(_size_app(), http2=http2)
    async with Client(base_url="http://app", transport=transport, timeout=5) as api:
        r = await api.post(path, json={"x": "j" * _BIG})
        assert r.text == str(_BIG + len('{"x":""}'))
        assert r.http_version == ("HTTP/2" if http2 else "HTTP/1.1")


@pytest.mark.parametrize("http2", [False, True], ids=["h1", "h2"])
@pytest.mark.parametrize("path", ["/body", "/stream", "/form"])
async def test_a_3_mib_multipart_upload_is_read_whole(http2: bool, path: str) -> None:
    transport = AppTransport(_size_app(), http2=http2)
    async with Client(base_url="http://app", transport=transport, timeout=5) as api:
        r = await api.post(
            path, files={"f": ("photo.jpg", b"\xff" * _BIG, "image/jpeg")}
        )
        assert r.status_code == 200
        if path == "/form":
            assert r.text == str(_BIG)
        else:
            assert int(r.text) > _BIG  # the file plus the multipart framing


@pytest.mark.parametrize("chunk", [None, "1024", "65536", "1048575"])
async def test_a_large_body_streams_in_any_chunk_size_http2(chunk: str | None) -> None:
    transport = AppTransport(_size_app(), http2=True)
    async with Client(base_url="http://app", transport=transport, timeout=5) as api:
        params = {"chunk": chunk} if chunk else None
        r = await api.post("/stream", content=b"c" * _BIG, params=params)
        assert r.text == str(_BIG)


@pytest.mark.parametrize("path", ["/body", "/stream"])
async def test_a_large_async_upload_is_read_whole_http2(path: str) -> None:
    transport = AppTransport(_size_app(), http2=True)
    async with Client(base_url="http://app", transport=transport, timeout=5) as api:
        r = await api.post(path, content=_pieces(_BIG))
        assert r.text == str(_BIG)


@pytest.mark.parametrize("chunk", [None, "300000", "600000"])
async def test_a_read_that_starts_late_still_gets_the_whole_body_http2(
    chunk: str | None,
) -> None:
    transport = AppTransport(_size_app(), http2=True)
    async with Client(base_url="http://app", transport=transport, timeout=5) as api:
        params = {"chunk": chunk} if chunk else None
        r = await api.post("/late", content=b"l" * _BIG, params=params)
        assert r.text == str(_BIG)


async def test_a_large_body_through_testclient_http2() -> None:
    async with TestClient(_size_app(), http2=True) as client:
        r = await client.post("/body", content=b"t" * _BIG)
        assert r.text == str(_BIG)
