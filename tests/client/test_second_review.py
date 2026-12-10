"""Defects found by the second review of the client (December 2026).

Each test failed on the reviewed commit. The HTTP/1.1 tests feed
`ClientProtocol` bytes directly; the HTTP/2 tests use the raw-frame peer.
"""

from __future__ import annotations

import importlib.util
import struct
import tracemalloc

import pytest

from stario.http.client._cookies import CookieJar, apply_set_cookie
from stario.http.client._h2 import H2Body
from stario.http.client._proxy import ProxyRules
from stario.http.client._url import absolute_url, build_url
from stario.http.headers import Headers
from stario_cython.client import H2Stream
from tests.client import h2peer as h2
from tests.client.h2peer import Peer
from tests.client.test_protocol import body_of, connect, get


def _get(peer: Peer) -> H2Stream:
    return peer.conn.submit(b"GET", b"https", b"example.com", b"/", Headers())


def _credit(frames: list[h2.Frame], stream: int = 0) -> int:
    return sum(
        struct.unpack(">I", f.payload)[0]
        for f in frames
        if f.kind == h2.WINDOW_UPDATE and f.stream == stream
    )


# -- HTTP/2: the connection window ------------------------------------------


async def test_a_finished_response_closed_unread_gives_its_window_back() -> None:
    """`async with client.stream()` that checks the status and leaves.

    The server already ended the stream, so nothing is reset; the unread
    bytes must still go back to the connection window, or 16 MiB of such
    responses stall the connection for good.
    """
    peer = Peer()
    peer.start()
    peer.take()
    size = 1_000_000
    for _ in range(9):  # nghttp2 acknowledges by half windows (8 MiB)
        stream = _get(peer)
        frames = [h2.headers(stream.stream_id, h2.status())]
        frames += [
            h2.data(stream.stream_id, b"x" * 16384) for _ in range(size // 16384)
        ]
        frames.append(h2.data(stream.stream_id, b"x" * (size % 16384), end=True))
        peer.feed(*frames)
        assert stream.closed
        assert stream.done
        await H2Body(stream).close(None)
    assert peer.conn.buffered == 0
    assert _credit(peer.take(h2.WINDOW_UPDATE)) >= 8 * 1024 * 1024


async def test_tiny_data_frames_hold_no_more_than_their_window() -> None:
    """Many 2-byte DATA frames: memory follows the bytes, not the frame count."""
    peer = Peer()
    peer.start()
    stream = _get(peer)
    peer.feed(h2.headers(stream.stream_id, h2.status()))
    frames = [h2.data(stream.stream_id, b"ab") for _ in range(100_000)]
    tracemalloc.start()
    try:
        peer.feed(*frames)
        held = tracemalloc.get_traced_memory()[0]
    finally:
        tracemalloc.stop()
    assert stream.buffered == 200_000
    assert held < 2 * 200_000
    out = b""
    while (chunk := stream.read()) is not None:
        out += chunk
    assert out == b"ab" * 100_000
    assert peer.conn.buffered == 0


async def test_a_body_that_is_not_bytes_is_refused_before_anything_is_sent() -> None:
    peer = Peer()
    peer.start()
    peer.take()
    for body in ("text", 5, bytearray(b"x")):
        with pytest.raises(TypeError):
            peer.conn.submit(
                b"POST",
                b"https",
                b"example.com",
                b"/",
                Headers(),
                body,  # type: ignore[arg-type]
            )
    assert not peer.take(h2.HEADERS)
    assert _get(peer).stream_id == 1  # no stream id was used


# -- HTTP/1.1 ---------------------------------------------------------------


async def test_a_lost_connection_does_not_end_a_close_delimited_body() -> None:
    """A reset in the middle of a body with no length is not its end."""
    protocol, _ = connect()
    get(protocol)
    protocol.data_received(b"HTTP/1.1 200 OK\r\n\r\npartial bo")
    protocol.connection_lost(ConnectionResetError(54, "Connection reset by peer"))
    assert not protocol.done
    assert protocol.failure is not None
    assert "Connection reset" in protocol.failure


async def test_a_clean_close_still_ends_a_close_delimited_body() -> None:
    protocol, _ = connect()
    get(protocol)
    protocol.data_received(b"HTTP/1.1 200 OK\r\n\r\nall of it")
    protocol.eof_received()
    protocol.connection_lost(None)
    assert protocol.done
    assert protocol.failure is None
    assert body_of(protocol) == b"all of it"


@pytest.mark.parametrize("status", [100, 102, 103, 104, 199])
async def test_an_interim_response_has_no_body_whatever_it_declares(
    status: int,
) -> None:
    """RFC 9110 section 15.2: a 1xx ends at its header section."""
    protocol, _ = connect()
    get(protocol)
    protocol.data_received(
        b"HTTP/1.1 %d X\r\ncontent-length: 17\r\n\r\n"
        b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\n\r\nok" % status
    )
    assert protocol.failure is None
    assert protocol.status_code == 200
    assert protocol.done
    assert body_of(protocol) == b"ok"


async def test_a_str_body_is_refused_and_the_connection_stays_usable() -> None:
    protocol, sink = connect()
    with pytest.raises(TypeError):
        protocol.send_request(b"POST", b"/x", b"example.com", Headers(), "text")  # type: ignore[arg-type]
    assert sink.wire == b""
    get(protocol)  # still idle: the next request goes out
    assert sink.wire.startswith(b"GET /x HTTP/1.1\r\n")


async def test_one_byte_chunks_hold_no_more_than_their_bytes() -> None:
    protocol, _ = connect()
    get(protocol)
    protocol.data_received(b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\n")
    piece = b"1\r\na\r\n" * 1000
    tracemalloc.start()
    try:
        for _ in range(100):
            protocol.data_received(piece)
        held = tracemalloc.get_traced_memory()[0]
    finally:
        tracemalloc.stop()
    assert protocol.buffered == 100_000
    assert held < 2 * 100_000
    assert body_of(protocol) == b"a" * 100_000


# -- cookies ----------------------------------------------------------------


@pytest.mark.parametrize("host", ["a.com.", "a.com"])
def test_a_domain_with_a_root_dot_is_not_a_domain_with_a_dot(host: str) -> None:
    """`Domain=com.` must not make a cookie for every `.com.` host."""
    jar = CookieJar()
    jar.store(host, "/", True, ["s=1; Domain=com.", "t=1; Domain=a.com."])
    assert len(jar) == 0
    assert jar.cookies_for("victim.com.", "/", True) == []
    assert jar.cookies_for("victim.com", "/", True) == []


def test_a_host_with_a_root_dot_is_the_same_host() -> None:
    jar = CookieJar()
    jar.store("api.example.com.", "/", True, ["s=1"])
    assert [n for n, _ in jar.cookies_for("api.example.com", "/", True)] == ["s"]


def test_an_attribute_over_1024_bytes_is_ignored() -> None:
    jar = CookieJar()
    jar.store("a.example", "/x/y", True, ["s=1; Path=/" + "p" * 60_000])
    (cookie,) = jar._cookies
    assert cookie.path == "/x"  # the default path, as with no Path at all


def test_call_cookies_are_read_as_the_jar_reads_them() -> None:
    lines = [
        "session=abc; admin=1; Path=/x",  # one cookie, not two
        "old=gone; Max-Age=0",  # removed
        'quoted="q v"',  # byte for byte, quotes kept
        "big=" + "x" * 5000,  # over 4096 bytes: ignored
        "s=1; Secure",  # Secure from a channel that is not: ignored
        "other=1; Domain=elsewhere.example",  # another site's domain: ignored
    ]
    cookies = {"old": "1"}
    apply_set_cookie(cookies, lines, "a.example", "/", False)
    jar = CookieJar()
    jar.store("a.example", "/", False, lines)
    assert cookies == {"session": "abc", "quoted": '"q v"'}
    assert sorted(cookies.items()) == sorted(jar.cookies_for("a.example", "/x", False))


def test_a_domain_that_names_the_host_makes_a_domain_cookie() -> None:
    """RFC 6265 section 5.3: `Domain=example.com` from example.com reaches
    its subdomains; no Domain does not."""
    jar = CookieJar()
    jar.store("example.com", "/", True, ["d=1; Domain=example.com", "h=1"])
    assert [n for n, _ in jar.cookies_for("x.example.com", "/", True)] == ["d"]
    assert sorted(n for n, _ in jar.cookies_for("example.com", "/", True)) == ["d", "h"]
    ip = CookieJar()
    ip.store("127.0.0.1", "/", True, ["d=1; Domain=127.0.0.1"])
    assert [n for n, _ in ip.cookies_for("127.0.0.1", "/", True)] == ["d"]


# -- secrets in messages ----------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://admin:1234/5678@proxy:3128",  # a password with an unencoded `/`
        "http://u:p?a#b@proxy.example:8080",  # ... with `?` and `#`
        "http://proxy:3128/?x=@y",  # an `@` in a query: must not move the host
        "http://proxy:3128/path",  # a proxy URL has no path
    ],
)
def test_a_proxy_url_that_could_move_the_host_is_refused(url: str) -> None:
    from stario.http.client._proxy import Proxy

    with pytest.raises(ValueError, match="proxy") as caught:
        Proxy(url)
    for secret in ("1234", "5678", "u:p", "admin"):
        assert secret not in str(caught.value)


def test_a_proxy_password_encoded_or_with_a_raw_at_is_read() -> None:
    import base64

    from stario.http.client._proxy import Proxy

    proxy = Proxy("http://admin:1234%2F5678@proxy:3128/")
    assert (proxy.host, proxy.port) == ("proxy", 3128)
    assert proxy.url == "http://proxy:3128"
    assert proxy.authorization == b"Basic " + base64.b64encode(b"admin:1234/5678")
    other = Proxy("http://u:p@ss@[::1]:8080")
    assert (other.host, other.port) == ("::1", 8080)
    assert other.authorization == b"Basic " + base64.b64encode(b"u:p@ss")


def test_a_bad_proxy_url_is_shown_without_its_credentials() -> None:
    rules = ProxyRules(None, True, {"HTTPS_PROXY": "http://admin:1234/5678@proxy:x"})
    with pytest.raises(ValueError, match="proxy") as caught:
        rules.for_origin("https", "example.com", 443)
    assert "1234" not in str(caught.value)
    assert "admin" not in str(caught.value)


@pytest.mark.parametrize("name", ["HTTP_PROXY", "http_proxy"])
def test_no_http_proxy_from_the_environment_under_cgi(name: str) -> None:
    rules = ProxyRules(None, True, {name: "http://attacker:1", "REQUEST_METHOD": "GET"})
    assert rules.for_origin("http", "example.com", 80) is None


@pytest.mark.parametrize(
    "url",
    [
        "https://bob:hun#ter2@h/",
        "https://bob:hun?ter2@h/",
        "https://bob:hun/ter2@h/",
        "//bob:hun#ter2@evil.example/",
    ],
)
def test_a_password_that_ends_the_authority_early_is_not_shown(url: str) -> None:
    from stario.http.client._url import absolute_url, shown_url

    assert "ter2" not in shown_url(url)
    assert "hun" not in shown_url(url)
    with pytest.raises(ValueError, match="invalid port") as caught:
        absolute_url(url if url.startswith("https") else "https:" + url)
    assert "hun" not in str(caught.value)
    assert "ter2" not in str(caught.value)


def test_an_at_sign_in_a_path_is_not_taken_for_credentials() -> None:
    from stario.http.client._url import shown_url

    assert shown_url("https://registry.npmjs.org/@types/node?k=1") == (
        "https://registry.npmjs.org/@types/node"
    )
    assert shown_url("https://[::1]:8/x@y") == "https://[::1]:8/x@y"


@pytest.mark.parametrize(
    "segment",
    ["%252e%252e", "..%2500", "..%2520", "%2e%2e%09", "..%00", ".. ", "..;x"],
)
def test_a_near_dot_segment_is_a_dot_segment(segment: str) -> None:
    from stario.http.client._url import _dot_segment

    assert _dot_segment(segment)


@pytest.mark.parametrize("segment", ["a%252fb", "%25", "..hidden", "a.b"])
def test_an_ordinary_segment_is_not_a_dot_segment(segment: str) -> None:
    from stario.http.client._url import _dot_segment

    assert not _dot_segment(segment)


_SECRET_URLS = [
    "https://bob:hunter2@api.example.com/",
    "https://api.example.com:0/?token=hunter2",
    "https://api.example.com/a\x01?token=hunter2",
    "ftp://bob:hunter2@api.example.com/?token=hunter2",
    "https:/bob:hunter2@h/",
    "https:bob:hunter2@h/",
    "https:\\\\bob:hunter2@h/",
    "//bob:hunter2@h/",
    "bob:hunter2@h",
]


@pytest.mark.parametrize("url", _SECRET_URLS)
def test_a_refused_url_is_shown_without_its_secrets(url: str) -> None:
    with pytest.raises(ValueError, match=r"URL|http") as caught:
        absolute_url(url)
    assert "hunter2" not in str(caught.value)


@pytest.mark.parametrize("url", [*_SECRET_URLS, "/x/..?token=hunter2"])
def test_a_refused_path_or_base_is_shown_without_its_secrets(url: str) -> None:
    from stario.http.client import Client

    with pytest.raises(ValueError, match=r".+") as caught:
        build_url("https://api.example.com/v1", url)
    assert "hunter2" not in str(caught.value)
    with pytest.raises(ValueError, match=r".+") as caught:
        Client(base_url="https://bob:hunter2@api.example.com/v1?token=hunter2")
    assert "hunter2" not in str(caught.value)


async def test_a_url_that_is_not_ascii_takes_no_connection() -> None:
    from stario.http.client import Client, Request, Transport

    transport = Transport()
    async with Client(transport=transport) as api:
        request = Request("GET", "http://127.0.0.1:9/\u017c?token=hunter2")
        with pytest.raises(ValueError, match="not ASCII") as caught:
            await api.send(request)
        assert "hunter2" not in str(caught.value)
        assert transport.stats()[1] == 0
    await transport.aclose()


# -- a request that cannot be sent ------------------------------------------


def _bad_requests(base: str) -> list:
    from stario.http.client import Request

    crlf = Request("GET", base + "/")
    crlf.headers.unsafe_add(b"x-a", b"line\nbreak")
    length = Request("GET", base + "/")
    length.headers.unsafe_add(b"content-length", b"3")
    return [crlf, length, Request("GE T", base + "/")]


async def test_a_request_that_cannot_be_sent_takes_no_connection() -> None:
    from stario import App, Context, Route, Writer
    from stario.http.client import Client, Transport
    from tests.client.net import serve_app

    app = App()

    async def hello(c: Context, w: Writer) -> None:
        w.text("hello")

    app.add(Route("GET /"), hello)
    transport = Transport()
    async with serve_app(app) as served, Client(transport=transport) as api:
        for request in _bad_requests(served.base):
            with pytest.raises(ValueError, match=r"Invalid|Do not set"):
                await api.send(request)
        assert transport.stats()[1] == 0  # nothing was dialled
        assert (await api.get(served.base + "/")).text == "hello"
        assert transport.stats()[1:] == (1, 1)
        for request in _bad_requests(served.base):
            with pytest.raises(ValueError, match=r"Invalid|Do not set"):
                await api.send(request)
        assert transport.stats()[1:] == (1, 1)  # the pooled connection stayed
        await transport.aclose()


# -- the pool -----------------------------------------------------------------


async def test_a_request_that_stops_waiting_leaves_no_waiter_behind() -> None:
    """A cancelled wait for an HTTP/2 connection's first SETTINGS."""
    import asyncio
    from types import SimpleNamespace

    from stario.http.client._dial import BY_ALPN, Destination
    from stario.http.client._pool import LoopState
    from stario_cython.client import Deadline

    loop = asyncio.get_running_loop()
    state = LoopState(
        loop,
        limit=1,
        connect_timeout=None,
        idle_connection_timeout=None,
        max_header_bytes=65536,
        forget=lambda _loop: None,
    )
    key = ("https", "example.com", 443)
    destination = Destination("https", "example.com", 443, None, None, BY_ALPN)
    # One connection that waits for its first SETTINGS, with a stream open.
    state.h2[key] = [  # type: ignore[assignment]
        SimpleNamespace(
            can_take=True, settings_received=False, active=True, usable=True
        )
    ]
    state.open[key] = 1
    try:
        first = asyncio.ensure_future(
            state.acquire(key, destination, Deadline(0.0, 0.0, loop), None)
        )
        second = asyncio.ensure_future(
            state.acquire(key, destination, Deadline(0.0, 0.0, loop), None)
        )
        await asyncio.sleep(0)
        assert len(state.waiters[key]) == 2
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        assert len(state.waiters[key]) == 1  # only the request still waiting
        state._wake_one(key)  # one wake reaches it
        await asyncio.sleep(0)
        assert key not in state.waiters or not state.waiters[key]
        second.cancel()
        await asyncio.gather(second, return_exceptions=True)
    finally:
        state.h2.clear()
        state.open.clear()
        state.close()


# -- paths under base_url -----------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "a%2f..%2fadmin",
        "a%2F%2e%2e%2Fadmin",
        "..;/admin",
        "a/..;x=1/admin",
        "a%5c..%5cb",
    ],
)
def test_a_dot_segment_behind_an_encoding_is_refused(path: str) -> None:
    with pytest.raises(ValueError, match="not a path under base_url"):
        build_url("https://api.example.com/v1", path)


@pytest.mark.parametrize("path", ["a%2Fb", "a;v=1/b", "files/..hidden", "a.b/c..d"])
def test_ordinary_segments_still_pass(path: str) -> None:
    assert build_url("https://api.example.com/v1", path).endswith("/v1/" + path)


# -- credentials and redirects ------------------------------------------------


def _two_origins() -> tuple:
    """Origin A redirects to origin B; B records the headers it receives."""
    from stario import App, Context, Route, Writer

    seen: list[dict[str, str | None]] = []
    b = App()

    async def record(c: Context, w: Writer) -> None:
        seen.append(
            {
                "authorization": c.req.headers.get("authorization"),
                "x-api-key": c.req.headers.get("x-api-key"),
            }
        )
        w.text("b")

    b.add(Route("GET /landed"), record)
    return b, seen


async def test_bearer_does_not_follow_a_redirect_to_another_origin() -> None:
    from stario import App, Context, Route, Writer
    from stario.http.client import Client, bearer
    from tests.client.net import serve_app

    b, seen = _two_origins()
    async with serve_app(b) as served_b:
        a = App()
        got: list[str | None] = []

        async def away(c: Context, w: Writer) -> None:
            got.append(c.req.headers.get("authorization"))
            w.redirect(served_b.base + "/landed", 302)

        async def near(c: Context, w: Writer) -> None:
            w.redirect("/away", 302)

        a.add(Route("GET /away"), away)
        a.add(Route("GET /near"), near)
        async with (
            serve_app(a) as served_a,
            Client(
                base_url=served_a.base,
                follow_redirects=True,
                middleware=[bearer("SECRET")],
            ) as api,
        ):
            response = await api.get("/near")
    assert response.text == "b"
    assert got == ["Bearer SECRET"]  # the same-origin hop carries it
    assert seen == [{"authorization": None, "x-api-key": None}]
    assert response.request.left_origin
    assert not response.history[0].request.left_origin


async def test_bearer_takes_a_function_and_keeps_the_callers_header() -> None:
    from stario import App, Context, Route, Writer
    from stario.http.client import AppTransport, Client, bearer

    app = App()

    async def echo(c: Context, w: Writer) -> None:
        w.text(c.req.headers.get("authorization") or "")

    app.add(Route("GET /"), echo)
    tokens = iter(["one", "two"])
    async with Client(
        base_url="https://api.test",
        transport=AppTransport(app),
        middleware=[bearer(lambda: next(tokens))],
    ) as api:
        assert (await api.get("/")).text == "Bearer one"
        assert (await api.get("/")).text == "Bearer two"
        mine = await api.get("/", headers={"authorization": "Basic x"})
        assert mine.text == "Basic x"


# -- a flood of zeros in a chunk size -----------------------------------------


async def test_a_flood_of_chunk_size_zeros_holds_no_memory() -> None:
    protocol, _ = connect()
    get(protocol)
    protocol.data_received(b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\n")
    zeros = b"0" * 65536
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        for _ in range(160):  # 10 MiB of zeros, as the socket would hand them over
            protocol.data_received(zeros)
        held = tracemalloc.get_traced_memory()[0] - before
    finally:
        tracemalloc.stop()
    assert protocol.failure is None
    assert protocol.buffered == 0
    assert held < 16 * 1024


def test_the_deadline_ends_a_flood_of_chunk_size_zeros() -> None:
    """The server never stops; the loop still runs and `timeout` ends it.

    On a real clock (`asyncio.run`): the suite's virtual clock moves only
    while the loop is idle, and this loop never is.
    """
    import asyncio

    from stario.http.client import Client
    from tests.client.net import Raw, read_request, serve_raw

    async def zeros(
        raw: Raw, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        await read_request(reader)
        writer.write(b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\n")
        while True:
            writer.write(b"0" * 65536)
            await writer.drain()

    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    async def main() -> float:
        loop = asyncio.get_running_loop()
        side = asyncio.ensure_future(ticker())
        started = loop.time()
        try:
            async with serve_raw(zeros) as raw, Client(base_url=raw.base) as api:
                with pytest.raises(TimeoutError):
                    await api.get("/", timeout=1.0)
        finally:
            side.cancel()
        return loop.time() - started

    took = asyncio.run(main())
    assert took < 5.0  # the deadline, at most one tick late
    assert ticks >= 10  # the loop was not starved while the zeros came in


async def test_a_handwritten_auth_middleware_as_the_docs_advise_does_not_leak() -> None:
    from stario import App, Context, Route, Writer
    from stario.http.client import Client, Request, Response, Send
    from tests.client.net import serve_app

    def api_key(key: str):
        def wrap(send: Send) -> Send:
            async def with_key(request: Request) -> Response:
                if not request.left_origin:
                    request.headers.set("authorization", f"Bearer {key}")
                return await send(request)

            return with_key

        return wrap

    b, seen = _two_origins()
    async with serve_app(b) as served_b:
        a = App()

        async def away(c: Context, w: Writer) -> None:
            w.redirect(served_b.base + "/landed", 302)

        a.add(Route("GET /away"), away)
        async with (
            serve_app(a) as served_a,
            Client(
                base_url=served_a.base,
                follow_redirects=True,
                middleware=[api_key("SECRET")],
            ) as api,
        ):
            response = await api.get("/away")
    assert response.text == "b"
    assert seen == [{"authorization": None, "x-api-key": None}]


# -- last review round ------------------------------------------------------


async def test_a_head_that_comes_in_slow_continuation_frames_is_progress() -> None:
    """Each CONTINUATION frame is bytes moving: the idle timeout does not trip."""
    import asyncio

    from stario_cython.client import Deadline

    loop = asyncio.get_running_loop()
    peer = Peer()
    peer.start()
    peer.take()
    stream = _get(peer)
    deadline = Deadline(0.0, 0.25, loop)
    stream.deadline = deadline
    deadline.task = asyncio.current_task()  # someone waits
    deadline.rearm()
    peer.feed(
        h2.headers(
            stream.stream_id, h2.status() + h2.literal(b"x-0", b"v"), end_headers=False
        )
    )
    gaps = []
    for i in range(1, 6):
        await asyncio.sleep(0.1)
        peer.feed(
            h2.continuation(
                stream.stream_id, h2.literal(b"x-%d" % i, b"v"), end_headers=i == 5
            )
        )
        gaps.append(deadline.gap_passed())
    deadline.task = None
    assert gaps == [False] * 5
    assert stream.head_ready


async def test_default_headers_come_back_with_the_call_on_its_first_origin() -> None:
    """A to B to A: the hop back to A carries the client's default headers
    again, as it carries the bearer token again; B gets neither."""
    from stario import App, Context, Route, Writer
    from stario.http.client import Client, bearer
    from tests.client.net import serve_app

    b = App()
    at_b: list[tuple[str | None, str | None]] = []
    at_a: list[tuple[str, str | None, str | None]] = []
    home: list[str] = []

    async def back(c: Context, w: Writer) -> None:
        at_b.append(
            (c.req.headers.get("x-api-key"), c.req.headers.get("authorization"))
        )
        w.redirect(home[0] + "/end", 302)

    b.add(Route("GET /back"), back)
    async with serve_app(b) as served_b:
        a = App()

        async def start(c: Context, w: Writer) -> None:
            at_a.append(
                (
                    "start",
                    c.req.headers.get("x-api-key"),
                    c.req.headers.get("authorization"),
                )
            )
            w.redirect(served_b.base + "/back", 302)

        async def end(c: Context, w: Writer) -> None:
            at_a.append(
                (
                    "end",
                    c.req.headers.get("x-api-key"),
                    c.req.headers.get("authorization"),
                )
            )
            w.text("done")

        a.add(Route("GET /start"), start)
        a.add(Route("GET /end"), end)
        async with serve_app(a) as served_a:
            home.append(served_a.base)
            async with Client(
                base_url=served_a.base,
                headers={"x-api-key": "KEY"},
                follow_redirects=True,
                middleware=[bearer("TOKEN")],
            ) as api:
                response = await api.get("/start")
    assert response.text == "done"
    assert at_b == [(None, None)]
    assert at_a == [("start", "KEY", "Bearer TOKEN"), ("end", "KEY", "Bearer TOKEN")]


# -- TLS: a body that ends with the connection -------------------------------


_CLOSE_DELIMITED = b"HTTP/1.1 200 OK\r\ncontent-type: text/plain\r\n\r\n"


def _tls_server(certs, close: str, payload: bytes):
    """A one-connection TLS server in a thread: reads a request head, sends
    `payload`, then ends with `close`. Returns (port, thread).

    Blocking sockets, so every byte is in the kernel before the close on
    every OS: an asyncio server's `abort()` right after a write throws the
    write away on Windows' proactor loop (the client then saw nothing at
    all, not a cut body). "tcp" is a FIN with no close_notify, what anyone
    on the path can send.
    """
    import socket
    import ssl
    import threading

    listener = socket.create_server(("127.0.0.1", 0))
    listener.settimeout(10)
    context = certs.server_context(alpn=["http/1.1"])

    def serve() -> None:
        with listener:
            try:
                raw, _ = listener.accept()
            except OSError:
                return
        raw.settimeout(10)
        try:
            tls = context.wrap_socket(raw, server_side=True)
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = tls.recv(65536)
                if not chunk:
                    return
                head += chunk
            tls.sendall(payload)
            if close == "close_notify":
                tls.unwrap()  # close_notify, and the client's in return
                raw.shutdown(socket.SHUT_WR)
            else:
                # SSLSocket.shutdown drops the TLS layer first: a bare FIN.
                tls.shutdown(socket.SHUT_WR)
            while raw.recv(65536):  # until the client closes its side
                pass
        except (OSError, ssl.SSLError):
            pass
        finally:
            raw.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return listener.getsockname()[1], thread


async def _tls_case(certs, close: str, head: bytes, body: bytes, read: str):
    """One response over TLS (HTTP/1.1), ended by `close`; what the client saw."""
    import asyncio

    from stario.http.client import Client, ProtocolError, Transport
    from stario.http.client import tls_context as client_tls

    port, thread = _tls_server(certs, close, head + body)
    transport = Transport(tls=client_tls(cafile=certs.ca, http2=False))
    got: list[bytes] = []
    try:
        async with Client(
            base_url=f"https://127.0.0.1:{port}", transport=transport
        ) as api:
            if read == "whole":
                return ("ok", (await api.get("/")).content)
            async with api.stream("GET", "/") as response:
                async for piece in response.iter_bytes():
                    got.append(piece)
            return ("ok", b"".join(got))
    except ProtocolError as exc:
        return ("error", str(exc), b"".join(got))
    finally:
        await transport.aclose()
        await asyncio.to_thread(thread.join, 10)


def _run_on(loop: str, coro):
    import asyncio

    if loop == "uvloop":
        import uvloop

        return uvloop.run(coro)
    return asyncio.run(coro)


LOOPS = [
    "asyncio",
    pytest.param(
        "uvloop",
        marks=pytest.mark.skipif(
            importlib.util.find_spec("uvloop") is None,
            reason="uvloop is not installed (Windows, and the wheel test images)",
        ),
    ),
]


@pytest.mark.parametrize("loop", LOOPS)
def test_a_body_that_ends_with_close_notify_is_whole(certs, loop: str) -> None:
    outcome = _run_on(
        loop, _tls_case(certs, "close_notify", _CLOSE_DELIMITED, b"all of it", "whole")
    )
    assert outcome == ("ok", b"all of it")


@pytest.mark.parametrize("loop", LOOPS)
def test_a_body_cut_by_a_bare_tcp_close_over_tls_fails(certs, loop: str) -> None:
    outcome = _run_on(
        loop, _tls_case(certs, "tcp", _CLOSE_DELIMITED, b"partial bo", "whole")
    )
    assert outcome[0] == "error"
    assert "close_notify" in outcome[1]


@pytest.mark.parametrize("loop", LOOPS)
def test_a_stream_keeps_what_it_read_before_a_bare_tcp_close(certs, loop: str) -> None:
    outcome = _run_on(
        loop, _tls_case(certs, "tcp", _CLOSE_DELIMITED, b"partial bo", "stream")
    )
    assert outcome[0] == "error"
    assert outcome[2] == b"partial bo"  # the caller keeps the bytes it read


@pytest.mark.parametrize("loop", LOOPS)
def test_a_body_with_a_length_does_not_need_close_notify(certs, loop: str) -> None:
    head = b"HTTP/1.1 200 OK\r\ncontent-length: 5\r\nconnection: close\r\n\r\n"
    outcome = _run_on(loop, _tls_case(certs, "tcp", head, b"hello", "whole"))
    assert outcome == ("ok", b"hello")


# -- the public path ----------------------------------------------------------


def test_every_public_client_name_shows_the_public_path() -> None:
    """The implementation modules are private (`_client`, `_models`, ...):
    every exported class and function names `stario.http.client` instead,
    so repr, tracebacks and pickles name a path that stays."""
    import stario.http.client as client

    aliases = {"Send", "ClientMiddleware"}  # `type` aliases: module is read-only
    for name in client.__all__:
        obj = getattr(client, name)
        module = getattr(obj, "__module__", "")
        if name in aliases:
            assert module.startswith("stario.http.client"), name
            continue
        assert module == "stario.http.client", f"{name}: {module}"
        assert getattr(client, obj.__qualname__) is obj


def test_public_client_values_pickle_by_the_public_path() -> None:
    import pickle

    from stario.http.client import ClientError, ProtocolError

    assert b"stario.http.client\n" in pickle.dumps(ProtocolError("x"), protocol=0)
    error = pickle.loads(pickle.dumps(ProtocolError("broken")))
    assert type(error) is ProtocolError
    assert isinstance(error, ClientError)
    assert repr(ProtocolError).startswith("<class 'stario.http.client.ProtocolError'")


# -- review of the cleanup round ----------------------------------------------


@pytest.mark.parametrize("bad", ["a\nb", "a\x00", "a\x7f", "\tab", "x\r"])
def test_a_control_character_in_a_cookie_is_refused_on_every_python(bad: str) -> None:
    """Python 3.14.6's SimpleCookie refuses these; 3.14.0's does not. The
    client refuses them on both, as the server always did."""
    from stario._cookie_wire import CookieError, cookie_pair
    from stario.exceptions import StarioError
    from stario.http.client._cookies import serialize_cookie_header

    with pytest.raises(CookieError, match="Control characters"):
        cookie_pair("n", bad)
    with pytest.raises(StarioError, match="Invalid cookie"):
        serialize_cookie_header({"n": bad})
    jar = CookieJar()
    with pytest.raises(StarioError, match="Invalid cookie"):
        jar.set("n", bad, domain="a.test")


def test_the_old_xxh64_module_warns_at_the_callers_line() -> None:
    import warnings

    from stario_cython.codecs import xxh64 as current

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        from stario_cython.xxh64 import xxh64
    assert xxh64 is current
    (warning,) = [w for w in caught if w.category is DeprecationWarning]
    assert warning.filename == __file__
    assert "stario_cython.codecs" in str(warning.message)
    assert xxh64(b"abc").hexdigest() == current(b"abc").hexdigest()


@pytest.mark.parametrize(
    ("module", "name"),
    [
        ("stario.datastar.format", "legacy_duration"),
        ("stario.datastar.format", "legacy_duration_ms"),
        ("stario.datastar.format", "warn_deprecated"),
        ("stario.testing.encode", "parse_set_cookie_headers"),
        ("stario.testing.encode", "FileData"),
        ("stario.testing.encode", "FormData"),
        ("stario.testing.encode", "QueryParamInput"),
        ("stario.testing.cookies", "morsels_from_lines"),
        ("stario.testing.types", "Headers"),
    ],
)
def test_a_name_the_59_module_had_still_resolves_and_warns(
    module: str, name: str
) -> None:
    import importlib
    import warnings

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        value = getattr(importlib.import_module(module), name)
    assert value is not None
    named = [w for w in caught if f"{module}.{name}" in str(w.message)]
    assert named, [str(w.message) for w in caught]
    assert all(w.category is DeprecationWarning for w in named)
    assert "Removed in 6.0" in str(named[0].message)


async def test_a_connection_the_client_ended_with_goaway_takes_no_new_stream() -> None:
    """Found by Hypothesis: a window overflow makes nghttp2 send GOAWAY
    (FLOW_CONTROL_ERROR). The connection is then not usable, at once."""
    peer = Peer()
    peer.start()
    conn = peer.conn
    _get(peer)
    peer.feed(h2.rst(1, 0), h2.window_update(0, 0x7FFFFFFF))
    assert conn.failure is not None
    assert "FLOW_CONTROL_ERROR" in conn.failure
    assert not conn.usable
    assert not conn.can_take
