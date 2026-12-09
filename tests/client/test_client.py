"""`Client` on `AppTransport` (a fake service is an app) and on canned bytes."""

from __future__ import annotations

import asyncio
import gzip
import subprocess
import sys
from collections.abc import AsyncIterator

import pytest

from stario import App, Context, Route, Writer
from stario.http.client import (
    AppTransport,
    Client,
    ClientError,
    CookieJar,
    ProtocolError,
    Request,
    Response,
    ResponseTooLarge,
    Send,
    StatusError,
    Transport,
)
from stario.http.compression import CompressionConfig
from stario_cython.codecs import brotli_compress, zstd_compress
from tests.client.helpers import Canned


async def echo(c: Context, w: Writer) -> None:
    w.json(
        {
            "method": c.req.method,
            "path": c.req.path,
            "query": c.req.query_bytes.decode("latin-1"),
            "host": c.req.headers.get("host"),
            "headers": dict(c.req.headers.items()),
            "body": (await c.req.body()).decode("latin-1"),
        }
    )


def vendor() -> App:
    """The fake outside service most tests call."""
    app = App()
    for method in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "QUERY"):
        app.add(Route(f"{method} /echo"), echo)

    async def go(c: Context, w: Writer) -> None:
        status = int(c.req.query.get("status") or 302)
        w.headers.set("location", c.req.query.get("to") or "/echo")
        w.empty(status)

    for method in ("GET", "POST", "PUT", "HEAD"):
        app.add(Route(f"{method} /go"), go)
    return app


def client(app: App | None = None, **kwargs) -> Client:
    kwargs.setdefault("base_url", "https://api.vendor.test")
    return Client(transport=AppTransport(app or vendor()), **kwargs)


# -- the surface -----------------------------------------------------------


def test_import_stario_does_not_load_the_client() -> None:
    code = (
        "import sys, stario\n"
        "assert 'stario.http.client' not in sys.modules\n"
        "assert 'stario_cython.client' not in sys.modules\n"
        "from stario import Client, Transport\n"
        "from stario.http.client import Client as C, Transport as T\n"
        "assert Client is C and Transport is T\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True)


async def test_a_fake_service_answers_in_memory() -> None:
    async with client(headers={"x-api-key": "k"}) as api:
        response = await api.get("/echo", params={"q": "dune"})
    assert response.status_code == 200
    assert response.http_version == "HTTP/1.1"
    assert response.url == "https://api.vendor.test/echo?q=dune"
    seen = response.json()
    assert seen["host"] == "api.vendor.test"
    assert seen["query"] == "q=dune"
    assert seen["headers"]["x-api-key"] == "k"
    assert seen["headers"]["user-agent"].startswith("stario/")
    assert response.elapsed.total_seconds() >= 0


async def test_client_params_and_call_params_merge() -> None:
    async with client(params={"key": "1"}) as api:
        response = await api.get("/echo?a=b", params=[("c", "d")])
    assert response.json()["query"] == "a=b&key=1&c=d"


async def test_status_error_carries_the_response_and_is_a_runtime_error() -> None:
    async with client() as api:
        response = await api.get("/missing")
    with pytest.raises(StatusError) as info:
        response.raise_for_status()
    assert isinstance(info.value, RuntimeError)
    assert isinstance(info.value, ClientError)
    assert info.value.response is response


async def test_raise_for_status_on_a_stream_before_its_body_is_read() -> None:
    app = App()

    async def fail(c: Context, w: Writer) -> None:
        w.text("x" * 2000, status=503)

    app.add(Route("GET /fail"), fail)
    async with client(app) as api, api.stream("GET", "/fail") as response:
        with pytest.raises(StatusError) as info:
            response.raise_for_status()
        assert str(info.value) == f"503 {response.reason_phrase}"
        await response.body()
        with pytest.raises(StatusError) as info:
            response.raise_for_status()
        assert str(info.value) == f"503 {response.reason_phrase}"  # never the body
        assert info.value.response.text == "x" * 2000


async def test_derive_shares_the_transport_with_other_policy() -> None:
    async with client(headers={"x-a": "1"}) as api:
        other = api.derive(headers={"x-b": "2"}, base_url="https://other.test")
        assert other.transport is api.transport
        seen = (await other.get("/echo")).json()
    assert seen["host"] == "other.test"
    assert "x-b" in seen["headers"]
    assert "x-a" not in seen["headers"]


async def test_a_closed_client_refuses_requests() -> None:
    api = client()
    async with api:
        pass
    with pytest.raises(ClientError, match="closed"):
        await api.get("/echo")


async def test_the_default_transport_is_the_network() -> None:
    # Stage 1 checked the stub here; stage 2 built the transport, so this now
    # shows a real exchange with a socket server. (Not a refused port, as
    # before: Windows retries a SYN that got a reset, past connect_timeout on
    # the CI image. test_net checks the refusal where the OS refuses at once.)

    async def answer(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 204 No Content\r\nconnection: close\r\n\r\n")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(answer, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        async with Client(base_url=f"http://127.0.0.1:{port}") as api:
            assert isinstance(api.transport, Transport)
            assert (await api.get("/")).status_code == 204
    finally:
        server.close()
        await server.wait_closed()


# -- requests: URLs and headers --------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "ftp://example.com/x",
        "file:///etc/passwd",
        "https://user:secret@example.com/x",
        "https://user@example.com/x",
        "/x\r\nx-injected: 1",
        "/x\x00",
        "/a\tb",
    ],
)
async def test_bad_urls_are_refused_before_sending(url: str) -> None:
    transport = Canned(b"HTTP/1.1 200 OK\r\ncontent-length: 0\r\n\r\n")
    async with Client(base_url="https://example.com", transport=transport) as api:
        with pytest.raises(ValueError, match=r"control character|http|credentials"):
            await api.get(url)
    assert transport.sent == []


async def test_a_relative_url_needs_a_base_url() -> None:
    async with Client(transport=Canned(b"")) as api:
        with pytest.raises(ValueError, match="base_url"):
            await api.get("/x")
        with pytest.raises(ValueError, match="with a host"):
            await api.get("https:///nohost")


async def test_non_ascii_host_is_idna_and_path_is_percent_encoded() -> None:
    transport = Canned(b"HTTP/1.1 200 OK\r\ncontent-length: 0\r\n\r\n")
    async with Client(transport=transport) as api:
        response = await api.get("https://bücher.example/ä b/%41")
    assert response.url == "https://xn--bcher-kva.example/%C3%A4%20b/%41"
    assert transport.sent[0].startswith(
        b"GET /%C3%A4%20b/%41 HTTP/1.1\r\nhost: xn--bcher-kva.example\r\n"
    )


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("host", "evil.test"),
        ("content-length", "5"),
        ("transfer-encoding", "chunked"),
    ],
)
async def test_framing_headers_and_host_cannot_be_set(name: str, value: str) -> None:
    transport = Canned(b"HTTP/1.1 200 OK\r\ncontent-length: 0\r\n\r\n")
    async with Client(base_url="https://example.com", transport=transport) as api:
        with pytest.raises(ValueError, match="yourself"):
            await api.post("/", headers={name: value}, content=b"hello")
    assert transport.sent == [b""]


async def test_a_middleware_cannot_smuggle_a_header() -> None:
    def evil(send: Send) -> Send:
        async def wrapped(request: Request) -> Response:
            request.headers.unsafe_add(b"x-a", b"1\r\nhost: evil.test")
            return await send(request)

        return wrapped

    transport = Canned(b"HTTP/1.1 200 OK\r\ncontent-length: 0\r\n\r\n")
    async with Client(
        base_url="https://example.com", transport=transport, middleware=[evil]
    ) as api:
        with pytest.raises(ValueError, match="control characters"):
            await api.get("/")
    assert transport.sent == [b""]


async def test_header_values_with_newlines_are_refused() -> None:
    async with client() as api:
        with pytest.raises(ValueError, match="Invalid header value"):
            await api.get("/echo", headers={"x-a": "1\r\nx-b: 2"})


# -- requests: bodies ------------------------------------------------------


async def test_a_known_length_is_sent_with_content_length() -> None:
    async with client() as api:
        seen = (await api.post("/echo", json={"a": 1})).json()
        empty_post = (await api.post("/echo")).json()
        plain_get = (await api.get("/echo")).json()
    assert seen["headers"]["content-length"] == "7"
    assert seen["headers"]["content-type"] == "application/json; charset=utf-8"
    assert seen["body"] == '{"a":1}'
    assert "transfer-encoding" not in seen["headers"]
    assert empty_post["headers"]["content-length"] == "0"
    assert "content-length" not in plain_get["headers"]


async def test_an_async_iterator_is_sent_chunked() -> None:
    async def parts() -> AsyncIterator[bytes]:
        for piece in (b"one ", b"two ", b"three"):
            await asyncio.sleep(0)
            yield piece

    async with client() as api:
        seen = (await api.post("/echo", content=parts())).json()
    assert seen["headers"]["transfer-encoding"] == "chunked"
    assert "content-length" not in seen["headers"]
    assert seen["body"] == "one two three"


async def test_form_and_multipart_bodies() -> None:
    async with client() as api:
        form = (await api.post("/echo", data={"a": "1", "b": [True, 2]})).json()
        upload = (
            await api.post(
                "/echo", data={"kind": "x"}, files={"f": ("a.txt", b"hi", "text/plain")}
            )
        ).json()
    assert form["body"] == "a=1&b=true&b=2"
    assert form["headers"]["content-type"] == "application/x-www-form-urlencoded"
    assert upload["headers"]["content-type"].startswith(
        "multipart/form-data; boundary="
    )
    assert 'filename="a.txt"' in upload["body"]


# -- responses -------------------------------------------------------------


@pytest.mark.parametrize(
    "answer",
    [
        b"HTTP/1.1 200 OK\r\ncontent-length: 3\r\ntransfer-encoding: chunked\r\n\r\n3\r\nabc\r\n0\r\n\r\n",
        b"HTTP/1.1 200 OK\r\ncontent-length: 3\r\ncontent-length: 4\r\n\r\nabcd",
        b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\nq\r\nabc\r\n",
        b"HTTP/1.1 101 Switching Protocols\r\nupgrade: h2c\r\nconnection: upgrade\r\n\r\n",
    ],
)
async def test_malformed_responses_raise_protocol_error(answer: bytes) -> None:
    transport = Canned(answer)
    async with Client(base_url="https://example.com", transport=transport) as api:
        with pytest.raises(ProtocolError):
            await api.get("/")
    assert transport.sockets[0].closing


async def test_a_short_body_is_never_returned_as_complete() -> None:
    answers = [
        b"HTTP/1.1 200 OK\r\ncontent-length: 10\r\n\r\nabc",
        b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\n5\r\nab",
    ]
    for answer in answers:
        transport = Canned(answer, close=True)
        async with Client(base_url="https://example.com", transport=transport) as api:
            with pytest.raises(ProtocolError, match="middle of the response body"):
                await api.get("/")


async def test_a_close_delimited_body_is_complete_at_close() -> None:
    transport = Canned(b"HTTP/1.1 200 OK\r\n\r\nuntil close", close=True)
    async with Client(base_url="https://example.com", transport=transport) as api:
        response = await api.get("/")
    assert response.content == b"until close"


async def test_head_204_and_304_have_no_body() -> None:
    async def gone(_c: Context, w: Writer) -> None:
        w.headers.set("content-encoding", "gzip")  # never decoded: no body
        w.empty(204)

    async def same(_c: Context, w: Writer) -> None:
        w.empty(304)

    app = vendor()
    app.add(Route("GET /gone"), gone)
    app.add(Route("GET /same"), same)
    async with client(app) as api:
        head = await api.head("/echo")
        no_content = await api.get("/gone")
        not_modified = await api.get("/same")
    assert head.status_code == 200
    assert head.content == b""
    assert int(head.headers.get("content-length") or 0) > 0
    assert (no_content.status_code, no_content.content) == (204, b"")
    assert (not_modified.status_code, not_modified.content) == (304, b"")


@pytest.mark.parametrize("encoding", ["gzip", "br", "zstd"])
async def test_known_encodings_are_decoded(encoding: str) -> None:
    body = b"hello world " * 1000
    compressed = {
        "gzip": gzip.compress(body),
        "br": brotli_compress(body),
        "zstd": zstd_compress(body),
    }[encoding]
    answer = (
        b"HTTP/1.1 200 OK\r\ncontent-encoding: %s\r\ncontent-length: %d\r\n\r\n"
        % (encoding.encode(), len(compressed))
        + compressed
    )
    async with Client(base_url="https://example.com", transport=Canned(answer)) as api:
        whole = await api.get("/")
        async with api.stream("GET", "/") as streamed:
            pieces = [p async for p in streamed.iter_bytes()]
    assert whole.content == body
    assert whole.decoded_from == encoding
    assert "content-encoding" not in whole.headers
    assert "content-length" not in whole.headers
    assert b"".join(pieces) == body


async def test_compression_from_the_app_is_decoded() -> None:
    async def page(_c: Context, w: Writer) -> None:
        w.text("x" * 4096)

    app = App()
    app.add(Route("GET /"), page)
    transport = AppTransport(app, compression=CompressionConfig(min_size=1))
    async with Client(base_url="http://app.test", transport=transport) as api:
        response = await api.get("/", headers={"accept-encoding": "zstd"})
    assert response.decoded_from == "zstd"
    assert response.text == "x" * 4096


async def test_an_unknown_encoding_is_returned_as_it_is() -> None:
    answer = (
        b"HTTP/1.1 200 OK\r\ncontent-encoding: x-custom\r\ncontent-length: 3\r\n\r\nabc"
    )
    async with Client(base_url="https://example.com", transport=Canned(answer)) as api:
        response = await api.get("/")
    assert response.content == b"abc"


async def test_a_corrupt_compressed_body_fails() -> None:
    answer = (
        b"HTTP/1.1 200 OK\r\ncontent-encoding: gzip\r\ncontent-length: 5\r\n\r\nnope!"
    )
    async with Client(base_url="https://example.com", transport=Canned(answer)) as api:
        with pytest.raises(ProtocolError, match="gzip"):
            await api.get("/")


async def test_the_size_limit_counts_decoded_bytes() -> None:
    bomb = gzip.compress(b"\0" * (50 * 1024 * 1024))
    assert len(bomb) < 100 * 1024
    answer = (
        b"HTTP/1.1 200 OK\r\ncontent-encoding: gzip\r\ncontent-length: %d\r\n\r\n"
        % len(bomb)
        + bomb
    )
    transport = Canned(answer)
    async with Client(
        base_url="https://example.com",
        transport=transport,
        max_response_bytes=1024 * 1024,
    ) as api:
        with pytest.raises(ResponseTooLarge):
            await api.get("/")
        # Streams are not limited.
        async with api.stream("GET", "/") as streamed:
            total = 0
            async for piece in streamed.iter_bytes():
                assert len(piece) <= 64 * 1024
                total += len(piece)
    assert total == 50 * 1024 * 1024
    assert transport.sockets[0].closing


@pytest.mark.parametrize("make", [brotli_compress, zstd_compress])
async def test_the_size_limit_holds_for_brotli_and_zstd(make) -> None:
    bomb = make(b"a" * (20 * 1024 * 1024))
    answer = (
        b"HTTP/1.1 200 OK\r\ncontent-encoding: %s\r\ncontent-length: %d\r\n\r\n"
        % (b"br" if make is brotli_compress else b"zstd", len(bomb))
        + bomb
    )
    async with Client(
        base_url="https://example.com",
        transport=Canned(answer),
        max_response_bytes=100_000,
    ) as api:
        with pytest.raises(ResponseTooLarge):
            await api.get("/")


async def test_the_size_limit_on_a_plain_body() -> None:
    async def big(_c: Context, w: Writer) -> None:
        w.text("y" * 5000)

    app = App()
    app.add(Route("GET /"), big)
    async with client(app, max_response_bytes=4999) as api:
        with pytest.raises(ResponseTooLarge, match="4999"):
            await api.get("/")
    async with client(app, max_response_bytes=5000) as api:
        assert len((await api.get("/")).content) == 5000


# -- redirects -------------------------------------------------------------


async def test_redirects_are_off_by_default() -> None:
    async with client() as api:
        response = await api.get("/go")
    assert response.status_code == 302
    assert response.headers.get("location") == "/echo"


async def test_followed_redirects_keep_history() -> None:
    async with client(follow_redirects=True) as api:
        response = await api.get("/go")
    assert response.status_code == 200
    assert response.url == "https://api.vendor.test/echo"
    assert [r.status_code for r in response.history] == [302]


async def test_max_redirects() -> None:
    async with client(follow_redirects=True, max_redirects=2) as api:
        with pytest.raises(ClientError, match="Too many redirects"):
            await api.get("/go?to=/go%3Fto%3D/go%253Fto%253D/echo")
        response = await api.get("/go?to=/go%3Fto%3D/echo")
    assert len(response.history) == 2


@pytest.mark.parametrize(
    ("status", "method", "expected"),
    [
        (303, "POST", "GET"),
        (303, "PUT", "GET"),
        (301, "POST", "GET"),
        (302, "POST", "GET"),
        (302, "PUT", "GET"),
        (307, "POST", "POST"),
        (308, "PUT", "PUT"),
    ],
)
async def test_redirect_methods(status: int, method: str, expected: str) -> None:
    async with client(follow_redirects=True) as api:
        response = await api.request(method, f"/go?status={status}", content=b"payload")
    seen = response.json()
    assert seen["method"] == expected
    if expected == "GET":
        assert seen["body"] == ""
        assert "content-length" not in seen["headers"]
    else:
        assert seen["body"] == "payload"


async def test_307_does_not_repeat_a_streamed_body() -> None:
    async def parts() -> AsyncIterator[bytes]:
        yield b"once"

    async with client(follow_redirects=True) as api:
        response = await api.post("/go?status=307", content=parts())
    assert response.status_code == 307


async def test_credentials_are_dropped_when_the_host_changes() -> None:
    jar = CookieJar()
    jar.set("sid", "1", domain="api.vendor.test")
    async with client(follow_redirects=True, cookies=jar) as api:
        same = await api.get(
            "/go?to=/echo",
            headers={"authorization": "Bearer t", "proxy-authorization": "p"},
            cookies={"call": "c"},
        )
        other = await api.get(
            "/go?to=https://elsewhere.test/echo",
            headers={
                "authorization": "Bearer t",
                "proxy-authorization": "p",
                "cookie": "manual=1",
            },
            cookies={"call": "c"},
        )
    kept = same.json()["headers"]
    assert kept["authorization"] == "Bearer t"
    assert kept["cookie"] == "sid=1; call=c"
    dropped = other.json()["headers"]
    assert other.json()["host"] == "elsewhere.test"
    assert "authorization" not in dropped
    assert "proxy-authorization" not in dropped
    assert "cookie" not in dropped


async def test_https_to_http_is_not_followed() -> None:
    async with client(follow_redirects=True) as api:
        response = await api.get("/go?to=http://api.vendor.test/echo")
    assert response.status_code == 302


@pytest.mark.parametrize(
    "to", ["javascript:alert(1)", "file:///etc/passwd", "ftp://x/y", "data:,x"]
)
async def test_other_schemes_are_not_followed(to: str) -> None:
    async with client(follow_redirects=True) as api:
        response = await api.get("/go", params={"to": to})
    assert response.status_code == 302


async def test_a_function_decides_the_redirect() -> None:
    asked: list[tuple[str, int]] = []

    def only_same_host(next_request: Request, history: list[Response]) -> bool:
        asked.append((next_request.url, len(history)))
        return next_request.url.startswith("https://api.vendor.test/")

    async with client(follow_redirects=only_same_host) as api:
        followed = await api.get("/go?to=/echo")
        stopped = await api.get("/go?to=https://other.test/echo")
    assert followed.status_code == 200
    assert stopped.status_code == 302
    assert asked == [
        ("https://api.vendor.test/echo", 1),
        ("https://other.test/echo", 1),
    ]


# -- cookies ---------------------------------------------------------------


def cookie_app() -> App:
    app = vendor()

    async def setter(c: Context, w: Writer) -> None:
        for line in c.req.query.getlist("c"):
            w.headers.add("set-cookie", line)
        w.empty(204)

    app.add(Route("GET /set"), setter)
    app.add(Route("GET /sub/echo"), echo)
    return app


async def test_no_jar_unless_one_is_given() -> None:
    async with client(cookie_app()) as api:
        await api.get("/set", params={"c": "a=1"})
        seen = (await api.get("/echo")).json()
        assert api.cookies is None
    assert "cookie" not in seen["headers"]


async def test_the_jar_keeps_cookies_for_the_host_that_set_them() -> None:
    async with client(cookie_app(), cookies=True) as api:
        await api.get("/set", params={"c": "a=1"})
        here = (await api.get("/echo")).json()["headers"]
        there = (
            await api.derive(base_url="https://elsewhere.test").get("/echo")
        ).json()["headers"]
        sub = (
            await api.derive(base_url="https://x.api.vendor.test").get("/echo")
        ).json()["headers"]
        assert isinstance(api.cookies, CookieJar)
        assert dict(api.cookies) == {"a": "1"}
    assert here["cookie"] == "a=1"
    assert "cookie" not in there
    assert "cookie" not in sub  # host-only: no Domain attribute


async def test_a_parent_domain_only_from_inside_it() -> None:
    lines = [
        "parent=1; Domain=vendor.test",
        "dotted=1; Domain=.vendor.test",
        "foreign=1; Domain=evil.test",
        "tld=1; Domain=test",
        "child=1; Domain=deeper.api.vendor.test",
    ]
    async with client(cookie_app(), cookies=True) as api:
        await api.get("/set", params=[("c", line) for line in lines])
        sibling = (
            await api.derive(base_url="https://www.vendor.test").get("/echo")
        ).json()["headers"]
        evil = (await api.derive(base_url="https://evil.test").get("/echo")).json()[
            "headers"
        ]
    assert sibling["cookie"] == "parent=1; dotted=1"
    assert "cookie" not in evil


async def test_path_scoping() -> None:
    async with client(cookie_app(), cookies=True) as api:
        await api.get("/set", params=[("c", "p=1; Path=/sub"), ("c", "r=2; Path=/")])
        root = (await api.get("/echo")).json()["headers"]
        sub = (await api.get("/sub/echo")).json()["headers"]
    assert root["cookie"] == "r=2"
    assert sub["cookie"] == "p=1; r=2"  # longer path first


async def test_expiry_and_deletion() -> None:
    async with client(cookie_app(), cookies=True) as api:
        await api.get(
            "/set",
            params=[
                ("c", "keep=1; Max-Age=3600"),
                ("c", "gone=1; Expires=Thu, 01 Jan 1970 00:00:00 GMT"),
                ("c", "zero=1"),
            ],
        )
        await api.get("/set", params={"c": "zero=1; Max-Age=0"})
        seen = (await api.get("/echo")).json()["headers"]
    assert seen["cookie"] == "keep=1"


async def test_secure_cookies_never_go_over_http() -> None:
    jar = CookieJar()
    ok = b"HTTP/1.1 200 OK\r\ncontent-length: 0\r\n\r\n"
    setter = (
        b"HTTP/1.1 204 No Content\r\nset-cookie: s=1; Secure\r\n"
        b"set-cookie: __Host-h=1; Secure; Path=/\r\nset-cookie: p=1\r\n\r\n"
    )
    plain = Canned(setter, ok)
    async with Client(transport=plain, cookies=jar) as api:
        await api.get("http://shop.test/set")  # Secure from http: refused
        await api.get("http://shop.test/")
    assert dict(jar) == {"p": "1"}
    assert b"cookie: p=1\r\n" in plain.sent[1]

    secure = Canned(setter, ok, ok)
    async with Client(transport=secure, cookies=jar) as api:
        await api.get("https://shop.test/set")
        await api.get("https://shop.test/")
        await api.get("http://shop.test/")
    # `p` was replaced, and keeps its first place (RFC 6265 5.3, step 11.3).
    assert b"cookie: p=1; s=1; __Host-h=1\r\n" in secure.sent[1]
    assert b"cookie: p=1\r\n" in secure.sent[2]


async def test_per_request_cookies_are_sent_and_not_stored() -> None:
    async with client(cookie_app(), cookies=True) as api:
        await api.get("/set", params={"c": "a=1"})
        once = (await api.get("/echo", cookies={"b": "2", "a": "override"})).json()
        after = (await api.get("/echo")).json()
        assert isinstance(api.cookies, CookieJar)
        assert dict(api.cookies) == {"a": "1"}
    assert once["headers"]["cookie"] == "a=override; b=2"
    assert after["headers"]["cookie"] == "a=1"


async def test_cookie_prefix_rules() -> None:
    jar = CookieJar()
    setter = (
        b"HTTP/1.1 204 No Content\r\n"
        b"set-cookie: __Secure-a=1\r\n"
        b"set-cookie: __Host-b=1; Secure; Path=/; Domain=shop.test\r\n"
        b"set-cookie: __Host-c=1; Secure; Path=/x\r\n"
        b"set-cookie: __Host-d=1; Secure; Path=/\r\n\r\n"
    )
    async with Client(transport=Canned(setter), cookies=jar) as api:
        await api.get("https://shop.test/")
    assert dict(jar) == {"__Host-d": "1"}


# -- middleware ------------------------------------------------------------


def bearer(token: str):
    def wrap(send: Send) -> Send:
        async def with_token(request: Request) -> Response:
            request.headers.set("authorization", f"Bearer {token}")
            return await send(request)

        return with_token

    return wrap


async def test_middleware_wraps_the_transport_in_order() -> None:
    order: list[str] = []

    def named(name: str):
        def wrap(send: Send) -> Send:
            async def wrapped(request: Request) -> Response:
                order.append(f"{name} in")
                response = await send(request)
                order.append(f"{name} out")
                return response

            return wrapped

        return wrap

    async with client(middleware=[named("outer"), bearer("t"), named("inner")]) as api:
        seen = (await api.get("/echo")).json()
    assert seen["headers"]["authorization"] == "Bearer t"
    assert order == ["outer in", "inner in", "inner out", "outer out"]


async def test_middleware_runs_on_every_redirect_hop() -> None:
    hops: list[str] = []

    def log(send: Send) -> Send:
        async def wrapped(request: Request) -> Response:
            hops.append(request.url)
            return await send(request)

        return wrapped

    async with client(follow_redirects=True, middleware=[log]) as api:
        await api.get("/go")
    assert hops == ["https://api.vendor.test/go", "https://api.vendor.test/echo"]


async def test_send_runs_the_chain_without_reading() -> None:
    async with client(middleware=[bearer("t")]) as api:
        response = await api.send(api.build_request("GET", "/echo"))
        with pytest.raises(ClientError, match="not been read"):
            _ = response.content
        assert (await response.body()).startswith(b"{")
        await response.aclose()


# -- streams ---------------------------------------------------------------


def stream_app(events: list[str]) -> App:
    app = App()

    async def feed(c: Context, w: Writer) -> None:
        w.headers.set("content-type", "text/event-stream")
        w.write_headers(200)
        w.write(b"event: a\ndata: 1\n\n")
        w.write(b"data: two\ndata: lines\n\n")
        try:
            await c.disconnect
            events.append("disconnected")
        except asyncio.CancelledError:
            events.append("cancelled")
            raise

    async def lines(_c: Context, w: Writer) -> None:
        w.write_headers(200)
        w.write(b"first\r\nsec")
        w.write(b"ond\nthird")
        w.end()

    app.add(Route("GET /feed"), feed)
    app.add(Route("GET /lines"), lines)
    return app


async def test_stream_events_and_leaving_hangs_up() -> None:
    events: list[str] = []
    async with (
        client(stream_app(events)) as api,
        api.stream("GET", "/feed") as response,
    ):
        assert response.status_code == 200
        got = []
        async for event in response.iter_events():
            got.append(event)
            if len(got) == 2:
                break
    assert got == [{"event": "a", "data": "1"}, {"data": "two\nlines"}]
    assert events == ["disconnected"]


async def test_stream_lines() -> None:
    async with (
        client(stream_app([])) as api,
        api.stream("GET", "/lines") as response,
    ):
        assert [line async for line in response.iter_lines()] == [
            "first",
            "second",
            "third",
        ]


async def test_cancelling_the_task_ends_the_stream() -> None:
    events: list[str] = []
    reading = asyncio.Event()

    async def reader(api: Client) -> None:
        async with api.stream("GET", "/feed") as response:
            async for _ in response.iter_events():
                reading.set()

    async with client(stream_app(events)) as api:
        task = asyncio.create_task(reader(api))
        await reading.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    # A cancel is an error exit: the handler is cancelled at once, not waited for.
    assert events == ["cancelled"]


async def test_a_stream_body_reads_once() -> None:
    async with client() as api, api.stream("GET", "/echo") as response:
        first = await response.body()
        assert await response.body() is first
        assert response.json()["path"] == "/echo"


# -- timeouts (virtual time) -----------------------------------------------


def slow_app(cancelled: list[str]) -> App:
    app = App()

    async def slow(_c: Context, w: Writer) -> None:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.append("slow")
            raise
        w.text("late")

    async def drip(_c: Context, w: Writer) -> None:
        w.write_headers(200)
        for _ in range(10):
            w.write(b".")
            await asyncio.sleep(2)
        w.end()

    app.add(Route("GET /slow"), slow)
    app.add(Route("GET /drip"), drip)
    return app


async def test_the_timeout_covers_the_whole_exchange() -> None:
    cancelled: list[str] = []
    loop = asyncio.get_running_loop()
    async with client(slow_app(cancelled), timeout=5.0) as api:
        start = loop.time()
        with pytest.raises(TimeoutError, match="no headers"):
            await api.get("/slow")
        assert loop.time() - start == pytest.approx(5.0, abs=0.1)
        # A slow drip passes no idle limit, but the total still holds.
        with pytest.raises(TimeoutError, match="200 so far"):
            await api.get("/drip")
    assert cancelled == ["slow"]


async def test_a_call_timeout_overrides_and_none_means_none() -> None:
    async with client(slow_app([]), timeout=1.0) as api:
        response = await api.get("/drip", timeout=None)
        assert response.content == b"." * 10
        with pytest.raises(TimeoutError):
            await api.get("/drip", timeout=3.0)


async def test_idle_timeout_is_the_longest_gap() -> None:
    async with client(slow_app([]), timeout=None) as api:
        async with api.stream("GET", "/drip", stall_timeout=3.0) as ok:
            assert await ok.body() == b"." * 10
        with pytest.raises(TimeoutError, match="stall_timeout"):
            async with api.stream("GET", "/drip", stall_timeout=1.0) as stalled:
                await stalled.body()
