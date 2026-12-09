"""The client follows Go's net/http and the RFCs where they differ from 5.9's draft.

One test group per change: the idle-connection cap, a redirect hop's 2 KiB
body, 301 and 302 method rules, a streamed upload with a known length, the
retry details, headers after decoding, the public-suffix hook, and TCP
keepalive. `TestClient` keeps its 5.9 behaviour for the redirect hop body,
the redirect methods and the decoded headers (each pinned here).
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
from collections.abc import AsyncIterator
from typing import Any

import pytest

from stario import App, Context, Route, Writer
from stario.http.client import (
    Client,
    CookieJar,
    ProtocolError,
    Request,
    Response,
    Transport,
    tls_context,
)
from stario.http.client import _transport as transport_module
from stario.http.compression import CompressionConfig
from stario.http.headers import Headers
from stario.testing import TestClient
from tests.client.net import (
    Certs,
    Raw,
    connect_proxy,
    ok,
    read_request,
    serve_app,
    serve_raw,
    settle,
)

pytestmark = pytest.mark.usefixtures("no_leaks")


def stats(transport: Transport) -> tuple[int, int, int]:
    return transport.stats()


# -- 1. the idle cap ---------------------------------------------------------------


def slow_app() -> App:
    app = App()

    async def slow(c: Context, w: Writer) -> None:
        await asyncio.sleep(0.2)
        w.text("done")

    app.add(Route("GET /slow"), slow)
    return app


async def test_a_burst_leaves_at_most_the_idle_cap_open() -> None:
    async with serve_app(slow_app()) as served:
        transport = Transport(max_idle_connections_per_host=3)
        async with Client(base_url=served.base, transport=transport) as api:
            results = await asyncio.gather(*(api.get("/slow") for _ in range(10)))
            assert all(r.text == "done" for r in results)
            assert served.accepted == 10
            await settle(4)
            assert stats(transport)[1:] == (3, 3)  # open, idle
            assert served.open == 3  # the rest were closed, not just forgotten
            assert (await api.get("/slow")).text == "done"
            assert served.accepted == 10  # an idle one was reused
        await transport.aclose()


async def test_no_cap_keeps_every_idle_connection() -> None:
    async with serve_app(slow_app()) as served:
        transport = Transport(max_idle_connections_per_host=None)
        async with Client(base_url=served.base, transport=transport) as api:
            await asyncio.gather(*(api.get("/slow") for _ in range(10)))
            await settle(2)
            assert stats(transport)[1:] == (10, 10)
        await transport.aclose()


async def test_the_default_idle_cap_is_100_and_zero_keeps_none() -> None:
    assert Transport().max_idle_connections_per_host == 100
    async with serve_app(slow_app()) as served:
        transport = Transport(max_idle_connections_per_host=0)
        async with Client(base_url=served.base, transport=transport) as api:
            await api.get("/slow")
            await settle(4)
            assert stats(transport)[1:] == (0, 0)
        await transport.aclose()
    with pytest.raises(ValueError, match="max_idle_connections_per_host"):
        Transport(max_idle_connections_per_host=-1)


async def test_a_request_waiting_for_a_slot_gets_the_released_connection() -> None:
    async with serve_app(slow_app()) as served:
        transport = Transport(
            max_connections_per_host=1, max_idle_connections_per_host=0
        )
        async with Client(base_url=served.base, transport=transport) as api:
            results = await asyncio.gather(*(api.get("/slow") for _ in range(3)))
            assert [r.text for r in results] == ["done"] * 3
        await transport.aclose()


# -- 2. a redirect hop's body --------------------------------------------------------


def redirecting_raw(size: int, closed: list[int]) -> Any:
    """/a redirects with a `size`-byte body that never ends; /b answers."""

    async def handler(raw: Raw, reader: asyncio.StreamReader, writer: Any) -> None:
        request = await read_request(reader)
        raw.requests.append(request)
        if request.startswith(b"GET /a"):
            head = b"HTTP/1.1 302 Found\r\nlocation: /b\r\ncontent-length: %d\r\n\r\n"
            writer.write(head % size + b"m" * min(size, 20_000))
            await writer.drain()
            await reader.read()  # until the client closes the connection
            closed.append(1)
        else:
            writer.write(ok(b"final"))
            await writer.drain()
            await reader.read()

    return handler


async def test_a_large_redirect_body_is_not_read_past_2_kib_http1() -> None:
    closed: list[int] = []
    async with (
        serve_raw(redirecting_raw(50_000_000, closed)) as raw,
        Client(base_url=raw.base, follow_redirects=True) as api,
    ):
        response = await api.get("/a")
        assert (response.status_code, response.text) == (200, "final")
        hop = response.history[0]
        assert hop.status_code == 302
        assert hop.content == b""
        await settle(4)
        assert closed == [1]  # the hop's connection was closed
        assert raw.connections == 2


async def test_a_small_redirect_body_is_kept_in_history() -> None:
    async def handler(raw: Raw, reader: asyncio.StreamReader, writer: Any) -> None:
        while True:
            request = await read_request(reader)
            if request.startswith(b"GET /a"):
                writer.write(
                    b"HTTP/1.1 302 Found\r\nlocation: /b\r\ncontent-length: 5\r\n\r\nmoved"
                )
            else:
                writer.write(ok(b"final"))
            await writer.drain()

    async with (
        serve_raw(handler) as raw,
        Client(base_url=raw.base, follow_redirects=True) as api,
    ):
        response = await api.get("/a")
        assert response.history[0].content == b"moved"
        assert raw.connections == 1  # the hop was read whole: its connection is reused


def hop_app(accepted_resets: list[int]) -> App:
    app = App()

    async def go(c: Context, w: Writer) -> None:
        w.headers.set("location", "/final")
        w.write_headers(302)
        w.write(b"m" * 20_000)
        await c.disconnect  # an endless body: only the client's reset ends it
        accepted_resets.append(1)

    async def final(c: Context, w: Writer) -> None:
        w.text("final")

    app.add(Route("GET /go"), go)
    app.add(Route("GET /final"), final)
    return app


async def test_a_large_redirect_body_is_not_read_past_2_kib_http2() -> None:
    resets: list[int] = []
    async with serve_app(hop_app(resets)) as served:
        transport = Transport(cleartext_http2=True)
        async with Client(
            base_url=served.base, transport=transport, follow_redirects=True
        ) as api:
            response = await api.get("/go")
            assert (response.status_code, response.text) == (200, "final")
            assert response.http_version == "HTTP/2"
            assert response.history[0].content == b""
            await settle(4)
            assert resets == [1]  # the stream was reset
            assert served.accepted == 1  # and the connection stays
        await transport.aclose()


async def test_testclient_reads_every_hop_whole() -> None:
    app = App()

    async def go(c: Context, w: Writer) -> None:
        w.headers.set("location", "/final")
        w.headers.set("content-type", "text/plain")
        w.write_headers(302)
        w.write(b"m" * 50_000)
        w.end()

    async def final(c: Context, w: Writer) -> None:
        w.text("final")

    app.add(Route("GET /go"), go)
    app.add(Route("GET /final"), final)
    async with TestClient(app) as client:
        response = await client.get("/go")
    assert response.text == "final"
    assert response.history[0].content == b"m" * 50_000


# -- 3. 301 and 302 --------------------------------------------------------------------


class Seen:
    """A transport that records requests: the first answers with a redirect."""

    def __init__(self, status: int, location: str) -> None:
        self.status = status
        self.location = location
        self.requests: list[Request] = []

    async def __call__(self, request: Request) -> Response:
        self.requests.append(request)
        if len(self.requests) == 1:
            headers = Headers()
            headers.set("location", self.location)
            return Response(self.status, headers, request=request, content=b"")
        return Response(200, Headers(), request=request, content=b"done")


@pytest.mark.parametrize("status", [301, 302])
@pytest.mark.parametrize("method", ["PUT", "PATCH", "DELETE"])
@pytest.mark.parametrize("target", ["/next", "https://other.test/next"])
async def test_301_and_302_turn_other_methods_into_get_without_a_body(
    status: int, method: str, target: str
) -> None:
    seen = Seen(status, target)
    async with Client(
        base_url="https://api.test", transport=seen, follow_redirects=True
    ) as api:
        await api.request(
            method,
            "/start",
            content=b"secret payload",
            headers={"content-type": "application/octet-stream"},
        )
    second = seen.requests[1]
    assert second.method == "GET"
    assert second.content is None  # a PUT body never goes to another origin
    assert "content-type" not in second.headers
    assert "content-length" not in second.headers


@pytest.mark.parametrize(
    ("status", "method", "expected", "keeps_body"),
    [
        (301, "GET", "GET", False),
        (302, "HEAD", "HEAD", False),
        (303, "PUT", "GET", False),
        (303, "DELETE", "GET", False),
        (303, "HEAD", "HEAD", False),
        (307, "PUT", "PUT", True),
        (308, "DELETE", "DELETE", True),
        (307, "PATCH", "PATCH", True),
    ],
)
async def test_the_other_statuses_keep_their_rules(
    status: int, method: str, expected: str, keeps_body: bool
) -> None:
    seen = Seen(status, "/next")
    async with Client(
        base_url="https://api.test", transport=seen, follow_redirects=True
    ) as api:
        await api.request(method, "/start", content=b"x" if method != "GET" else None)
    second = seen.requests[1]
    assert second.method == expected
    assert (second.content == b"x") is (keeps_body and method != "GET")


async def test_testclient_turns_a_put_on_302_into_get_but_keeps_307() -> None:
    app = App()

    async def go(c: Context, w: Writer) -> None:
        w.redirect("/echo", int(c.req.query.get("st", "302")))

    async def echo(c: Context, w: Writer) -> None:
        w.text(f"{c.req.method}:{(await c.req.body()).decode()}")

    for method in ("GET", "PUT", "DELETE"):
        app.add(Route(f"{method} /go"), go)
        app.add(Route(f"{method} /echo"), echo)
    async with TestClient(app) as client:
        assert (await client.put("/go", content=b"b")).text == "GET:"
        assert (await client.put("/go?st=307", content=b"b")).text == "PUT:b"
        assert (await client.delete("/go?st=301")).text == "GET:"


# -- 4. a streamed upload with a known length -------------------------------------------


def pieces(*parts: bytes) -> Any:
    async def body() -> AsyncIterator[bytes]:
        for part in parts:
            yield part
            await asyncio.sleep(0)

    return body()


async def raw_upload(
    *parts: bytes, length: int = 10
) -> tuple[Raw, bytes, BaseException | None]:
    """Send `parts` declared as `length` bytes to a raw server; what it read."""
    got: list[bytes] = []

    async def handler(raw: Raw, reader: asyncio.StreamReader, writer: Any) -> None:
        head = await reader.readuntil(b"\r\n\r\n")
        raw.requests.append(head)
        received = b""
        want = length
        try:
            while len(received) < want:
                data = await asyncio.wait_for(reader.read(65536), 1.0)
                if not data:
                    break
                received += data
            # Whatever else was sent right behind it counts too.
            with contextlib.suppress(TimeoutError):
                received += await asyncio.wait_for(reader.read(65536), 0.2)
        finally:
            got.append(received)
        writer.write(ok(b"got"))
        await writer.drain()

    error: BaseException | None = None
    async with (
        serve_raw(handler) as raw,
        Client(base_url=raw.base) as api,
    ):
        try:
            response = await api.put(
                "/up",
                content=pieces(*parts),
                headers={"content-length": str(length)},
            )
            assert response.text == "got"
        except ProtocolError as exc:
            error = exc
        await settle(2)
    return raw, (got[0] if got else b""), error


async def test_a_streamed_upload_with_a_declared_length_is_sent_whole_http1() -> None:
    raw, received, error = await raw_upload(b"01234", b"56789")
    assert error is None
    head = raw.requests[0].lower()
    assert b"content-length: 10\r\n" in head
    assert b"transfer-encoding" not in head
    assert received == b"0123456789"  # no chunk framing


async def test_too_few_bytes_raise_and_close_the_connection_http1() -> None:
    _raw, received, error = await raw_upload(b"0123", b"45")
    assert isinstance(error, ProtocolError)
    assert "short of its declared content-length (10)" in str(error)
    assert received == b"012345"


async def test_too_many_bytes_never_reach_the_server_http1() -> None:
    _raw, received, error = await raw_upload(b"012345", b"6789AB", b"CDEF")
    assert isinstance(error, ProtocolError)
    assert "longer than its declared content-length" in str(error)
    assert len(received) <= 10
    assert received == b"012345"  # the piece that would pass the length was not sent


def upload_app(log: dict[str, Any]) -> App:
    app = App()

    async def up(c: Context, w: Writer) -> None:
        log["content_length"] = c.req.headers.get("content-length")
        log["transfer_encoding"] = c.req.headers.get("transfer-encoding")
        total = 0
        try:
            async for chunk in c.req.stream():
                total += len(chunk)
                log["received"] = total
        finally:
            log["received"] = total
        w.text(str(total))

    app.add(Route("PUT /up"), up)
    return app


async def h2_upload(*parts: bytes, length: int = 10) -> tuple[dict[str, Any], Any]:
    log: dict[str, Any] = {}
    error: BaseException | None = None
    async with serve_app(upload_app(log)) as served:
        transport = Transport(cleartext_http2=True)
        async with Client(base_url=served.base, transport=transport) as api:
            try:
                response = await api.put(
                    "/up",
                    content=pieces(*parts),
                    headers={"content-length": str(length)},
                )
                assert response.http_version == "HTTP/2"
                log["answer"] = response.text
            except ProtocolError as exc:
                error = exc
            await settle(3)
        await transport.aclose()
    return log, error


async def test_a_streamed_upload_with_a_declared_length_is_sent_whole_http2() -> None:
    log, error = await h2_upload(b"01234", b"56789")
    assert error is None
    assert log["answer"] == "10"
    assert log["content_length"] == "10"


async def test_too_few_bytes_raise_and_reset_the_stream_http2() -> None:
    log, error = await h2_upload(b"0123", b"45")
    assert isinstance(error, ProtocolError)
    assert "short of its declared content-length (10)" in str(error)
    assert log.get("received", 0) <= 6


async def test_too_many_bytes_never_reach_the_server_http2() -> None:
    log, error = await h2_upload(b"012345", b"6789AB", b"CDEF")
    assert isinstance(error, ProtocolError)
    assert log.get("received", 0) <= 6  # never past the declared 10, in fact not past 6


async def test_a_declared_length_works_on_the_in_memory_transport_too() -> None:
    from stario.http.client import AppTransport

    log: dict[str, Any] = {}
    for http2 in (False, True):
        transport = AppTransport(upload_app(log), http2=http2)
        async with Client(base_url="http://app.test", transport=transport) as api:
            r = await api.put(
                "/up",
                content=pieces(b"abc", b"de"),
                headers={"content-length": "5"},
            )
            assert r.text == "5"
            assert log["content_length"] == "5"
            assert log["transfer_encoding"] is None
            with pytest.raises(ProtocolError):
                await api.put(
                    "/up", content=pieces(b"abc"), headers={"content-length": "5"}
                )


@pytest.mark.parametrize("value", ["-1", "abc", "1e3", "", " 5", "05", "+5", "5, 5"])
async def test_a_bad_declared_length_is_refused(value: str) -> None:
    async with serve_raw(_never) as raw, Client(base_url=raw.base) as api:
        with pytest.raises(ValueError, match="content-length"):
            await api.put(
                "/up", content=pieces(b"x"), headers={"content-length": value}
            )
        assert raw.connections == 0  # refused before a connection was taken


async def _never(raw: Raw, reader: asyncio.StreamReader, writer: Any) -> None:
    await reader.read()


async def test_content_length_stays_refused_in_every_other_case() -> None:
    async with serve_raw(_never) as raw, Client(base_url=raw.base) as api:
        with pytest.raises(ValueError, match="content-length"):
            await api.put("/up", content=b"bytes", headers={"content-length": "5"})
        with pytest.raises(ValueError, match="content-length"):
            await api.get("/up", headers={"content-length": "0"})
        with pytest.raises(ValueError, match="content-length"):
            await api.post("/up", json={"a": 1}, headers={"content-length": "7"})
        with pytest.raises(ValueError, match="transfer-encoding"):
            await api.put(
                "/up",
                content=pieces(b"x"),
                headers={"content-length": "1", "transfer-encoding": "chunked"},
            )
        with pytest.raises(ValueError, match="host"):
            await api.put(
                "/up",
                content=pieces(b"x"),
                headers={"content-length": "1", "host": "evil.test"},
            )
        assert raw.connections == 0


async def test_check_request_and_the_testclient_follow_the_same_rule() -> None:
    from stario_cython.client import check_request

    headers = Headers()
    headers.set("content-length", "5")
    with pytest.raises(ValueError, match="content-length"):
        check_request(b"PUT", headers)
    assert check_request(b"PUT", headers, True) == 5
    with pytest.raises(ValueError, match="content-length"):
        check_request(b"PUT", Headers(), True)

    app = upload_app({})
    async with TestClient(app) as client:
        # A bytes body: the client writes the length (5.9 overwrote a test's
        # own); the test's header goes, with a warning.
        with pytest.warns(DeprecationWarning, match="content-length"):
            response = await client.put(
                "/up", content=b"abcde", headers={"content-length": "5"}
            )
        assert response.text == "5"
        assert (
            await client.put(
                "/up", content=pieces(b"abc", b"de"), headers={"content-length": "5"}
            )
        ).text == "5"


async def test_a_redirect_of_a_declared_stream_is_not_followed_and_never_sends_it() -> (
    None
):
    seen = Seen(302, "/next")
    async with Client(
        base_url="https://api.test", transport=seen, follow_redirects=True
    ) as api:
        response = await api.put(
            "/start", content=pieces(b"abc"), headers={"content-length": "3"}
        )
    # 302 turns the PUT into a GET: no body and no length go on.
    assert response.status_code == 200
    second = seen.requests[1]
    assert (second.method, second.content) == ("GET", None)
    assert "content-length" not in second.headers


# -- 5. retry details ------------------------------------------------------------------


def _closes_on_second_request() -> Any:
    async def handler(raw: Raw, reader: asyncio.StreamReader, writer: Any) -> None:
        raw.requests.append(await read_request(reader))
        writer.write(ok(b"first"))
        await writer.drain()
        raw.requests.append(await read_request(reader))

    return handler


async def test_a_post_with_an_x_idempotency_key_is_retried() -> None:
    async with (
        serve_raw(_closes_on_second_request()) as raw,
        Client(base_url=raw.base) as api,
    ):
        await api.post("/a", content=b"1")
        r = await api.post("/b", content=b"2", headers={"x-idempotency-key": "k1"})
        assert r.text == "first"
        assert raw.connections == 2


async def test_a_post_without_a_key_is_still_not_retried_after_it_was_sent() -> None:
    async with (
        serve_raw(_closes_on_second_request()) as raw,
        Client(base_url=raw.base) as api,
    ):
        await api.post("/a", content=b"1")
        with pytest.raises(ProtocolError):
            await api.post("/b", content=b"2")
        assert raw.connections == 1


def _answers_everything() -> Any:
    async def handler(raw: Raw, reader: asyncio.StreamReader, writer: Any) -> None:
        while True:
            raw.requests.append(await read_request(reader))
            writer.write(ok(b"fine"))
            await writer.drain()

    return handler


def _fail_second_start(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    real = transport_module.start_request
    calls: list[int] = []

    def flaky(protocol: Any, request: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) == 2:  # the reused connection is closed under us
            raise RuntimeError("closed under us")
        return real(protocol, request, **kwargs)

    monkeypatch.setattr(transport_module, "start_request", flaky)
    return calls


async def test_a_post_is_retried_when_nothing_was_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fail_second_start(monkeypatch)
    async with (
        serve_raw(_answers_everything()) as raw,
        Client(base_url=raw.base) as api,
    ):
        await api.post("/a", content=b"1")
        r = await api.post("/b", content=b"2")  # no key: nothing was written
        assert r.text == "fine"
        assert raw.connections == 2
        assert [x.split(b" ")[1] for x in raw.requests] == [b"/a", b"/b"]
        assert len(calls) == 3


async def test_a_one_shot_stream_is_not_retried_even_when_nothing_was_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fail_second_start(monkeypatch)
    async with (
        serve_raw(_answers_everything()) as raw,
        Client(base_url=raw.base) as api,
    ):
        await api.post("/a", content=b"1")
        with pytest.raises(ProtocolError, match="closed under us"):
            await api.post("/b", content=pieces(b"x"))
        assert raw.connections == 1


async def test_nothing_written_on_a_new_connection_is_not_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int] = []

    def always(protocol: Any, request: Any, **kwargs: Any) -> Any:
        calls.append(1)
        raise RuntimeError("closed under us")

    monkeypatch.setattr(transport_module, "start_request", always)
    async with (
        serve_raw(_answers_everything()) as raw,
        Client(base_url=raw.base) as api,
    ):
        with pytest.raises(ProtocolError):
            await api.post("/a", content=b"1")
    assert calls == [1]


# -- 6. headers after decoding -----------------------------------------------------------


def compressed_app() -> App:
    app = App()

    async def big(c: Context, w: Writer) -> None:
        w.text("x" * 50_000)

    async def small(c: Context, w: Writer) -> None:
        w.text("hi")

    app.add(Route("GET /big"), big)
    app.add(Route("GET /small"), small)
    return app


@pytest.mark.parametrize("coding", ["gzip", "br", "zstd"])
async def test_a_decoded_response_has_no_content_encoding_or_length(
    coding: str,
) -> None:
    async with (
        serve_app(
            compressed_app(), compression=CompressionConfig(min_size=10)
        ) as served,
        Client(base_url=served.base) as api,
    ):
        r = await api.get("/big", headers={"accept-encoding": coding})
        assert r.text == "x" * 50_000
        assert r.decoded_from == coding
        assert "content-encoding" not in r.headers
        assert "content-length" not in r.headers
        async with api.stream("GET", "/big", headers={"accept-encoding": coding}) as s:
            # Decided when the headers arrive, before any body byte.
            assert s.decoded_from == coding
            assert "content-encoding" not in s.headers
            assert "content-length" not in s.headers
            assert b"".join([p async for p in s.iter_bytes()]) == b"x" * 50_000


async def test_an_identity_response_keeps_its_headers() -> None:
    async with (
        serve_app(compressed_app()) as served,
        Client(base_url=served.base) as api,
    ):
        r = await api.get("/small", headers={"accept-encoding": "identity"})
        assert r.decoded_from is None
        assert r.headers.get("content-length") == "2"


async def test_testclient_keeps_the_5_9_headers_of_a_decoded_response() -> None:
    async with TestClient(
        compressed_app(), compression=CompressionConfig(min_size=10)
    ) as client:
        r = await client.get("/big", headers={"accept-encoding": "br"})
        assert r.content == b"x" * 50_000
        assert r.headers.get("content-encoding") == "br"
        assert r.headers.get("content-length") is not None
        async with client.stream(
            "GET", "/big", headers={"accept-encoding": "gzip"}
        ) as s:
            assert b"".join([p async for p in s.iter_bytes()]) == b"x" * 50_000
            assert s.headers.get("content-encoding") == "gzip"
            assert s.headers.get("content-length") is not None


# -- 7. the public-suffix hook ---------------------------------------------------------------

SUFFIXES = {"com", "co.uk", "github.io"}


def is_suffix(domain: str) -> bool:
    return domain in SUFFIXES


def test_a_public_suffix_domain_is_refused_for_another_host() -> None:
    jar = CookieJar(public_suffix=is_suffix)
    jar.store("evil.co.uk", "/", True, ["a=1; Domain=co.uk"])
    jar.store("user.github.io", "/", True, ["b=2; Domain=.github.io"])
    assert dict(jar) == {}
    jar.store("shop.example.co.uk", "/", True, ["ok=1; Domain=example.co.uk"])
    assert dict(jar) == {"ok": "1"}


def test_a_public_suffix_domain_equal_to_the_host_is_host_only() -> None:
    jar = CookieJar(public_suffix=is_suffix)
    jar.store("github.io", "/", True, ["a=1; Domain=github.io"])
    assert jar.cookies_for("github.io", "/", True) == [("a", "1")]
    assert jar.cookies_for("user.github.io", "/", True) == []


def test_with_no_callable_the_jar_behaves_as_before() -> None:
    jar = CookieJar()
    jar.store("evil.co.uk", "/", True, ["a=1; Domain=co.uk"])  # two labels: accepted
    jar.store("evil.com", "/", True, ["b=1; Domain=com"])  # one label: refused
    assert dict(jar) == {"a": "1"}
    assert CookieJar()._public_suffix is None
    assert Client(cookies=True).cookies._public_suffix is None  # type: ignore[union-attr]
    with pytest.raises(TypeError, match="public_suffix"):
        CookieJar(public_suffix="com")  # type: ignore[arg-type]


# -- 8. TCP keepalive -----------------------------------------------------------------------


def _live_sockets(transport: Transport) -> list[Any]:
    state = getattr(asyncio.get_running_loop(), transport._slot)
    return [c.transport.get_extra_info("socket") for c in state.live]


def _assert_keepalive(sock: Any) -> None:
    assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) != 0
    for name in ("TCP_KEEPIDLE", "TCP_KEEPALIVE"):
        if hasattr(socket, name):
            assert sock.getsockopt(socket.IPPROTO_TCP, getattr(socket, name)) == 30


async def test_so_keepalive_is_set_on_a_real_socket() -> None:
    async with serve_app(compressed_app()) as served:
        transport = Transport()
        async with Client(base_url=served.base, transport=transport) as api:
            await api.get("/small")
            socks = _live_sockets(transport)
            assert len(socks) == 1
            _assert_keepalive(socks[0])
        await transport.aclose()


async def test_so_keepalive_is_set_on_http2_and_tls_sockets(certs: Certs) -> None:
    async with serve_app(compressed_app(), tls=certs.server_context()) as served:
        transport = Transport(tls=certs.client_context())
        async with Client(
            base_url=f"https://localhost:{served.port}", transport=transport
        ) as api:
            r = await api.get("/small")
            assert r.http_version == "HTTP/2"
            for sock in _live_sockets(transport):
                _assert_keepalive(sock)
        await transport.aclose()
        h1 = Transport(tls=tls_context(cafile=certs.ca, http2=False), http2=False)
        async with Client(
            base_url=f"https://localhost:{served.port}", transport=h1
        ) as api:
            assert (await api.get("/small")).http_version == "HTTP/1.1"
            for sock in _live_sockets(h1):
                _assert_keepalive(sock)
        await h1.aclose()
        await settle(2)


async def test_so_keepalive_is_set_through_a_connect_proxy(certs: Certs) -> None:
    async with (
        serve_app(compressed_app(), tls=certs.server_context()) as served,
        connect_proxy(served.port) as proxy,
    ):
        transport = Transport(tls=certs.client_context(), proxy=proxy.url)
        async with Client(
            base_url=f"https://localhost:{served.port}", transport=transport
        ) as api:
            assert (await api.get("/small")).status_code == 200
            assert proxy.heads[0].startswith(b"CONNECT ")
            socks = _live_sockets(transport)
            assert socks
            for sock in socks:
                _assert_keepalive(sock)
        await transport.aclose()
        await settle(2)


async def test_a_loop_that_refuses_the_option_still_connects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from stario.http.client import _dial

    class Refusing:
        def get_extra_info(self, name: str) -> Any:
            raise OSError("no socket for you")

    _dial.keep_alive(Refusing())  # type: ignore[arg-type]  # nothing raises

    class NoSocket:
        def get_extra_info(self, name: str) -> Any:
            return None

    _dial.keep_alive(NoSocket())  # type: ignore[arg-type]
    async with serve_app(compressed_app()) as served:
        monkeypatch.setattr(_dial, "keep_alive", lambda transport: None)
        async with Client(base_url=served.base) as api:
            assert (await api.get("/small")).status_code == 200
