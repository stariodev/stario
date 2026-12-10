"""Defects found by the stage 1 review, each first shown failing, then fixed."""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import tracemalloc
from collections.abc import AsyncIterator

import pytest

from stario import App, Context, Route, Writer
from stario.http.client import (
    AppTransport,
    Client,
    CookieJar,
    ProtocolError,
    ResponseTooLarge,
)
from stario.http.headers import Headers
from stario_cython.client import ClientProtocol
from stario_cython.codecs import brotli_compress, zstd_compress
from tests.client.helpers import Canned
from tests.client.test_protocol import Sink

OK = b"HTTP/1.1 200 OK\r\ncontent-length: 0\r\n\r\n"
MiB = 1024 * 1024


def encoded(encoding: bytes, body: bytes) -> bytes:
    return (
        b"HTTP/1.1 200 OK\r\ncontent-encoding: %s\r\ncontent-length: %d\r\n\r\n"
        % (encoding, len(body))
        + body
    )


# -- 1. a compressed body cannot blow memory past the limit -------------------

BOMB = 64 * MiB


@pytest.fixture(scope="module")
def bombs() -> dict[bytes, bytes]:
    zeros = bytes(BOMB)
    return {
        b"br": brotli_compress(zeros),
        b"zstd": zstd_compress(zeros),
        b"gzip": gzip.compress(zeros, compresslevel=9),
    }


@pytest.mark.parametrize("encoding", [b"br", b"zstd", b"gzip"])
async def test_a_bomb_stops_at_the_limit_in_memory(
    bombs: dict[bytes, bytes], encoding: bytes
) -> None:
    transport = Canned(encoded(encoding, bombs[encoding]))
    async with Client(
        base_url="https://x.test", transport=transport, max_response_bytes=MiB
    ) as api:
        tracemalloc.start()
        try:
            with pytest.raises(ResponseTooLarge):
                await api.get("/")
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    assert peak < 4 * MiB, peak


@pytest.mark.parametrize("encoding", [b"br", b"zstd", b"gzip"])
async def test_a_stream_decodes_piece_by_piece(
    bombs: dict[bytes, bytes], encoding: bytes
) -> None:
    transport = Canned(encoded(encoding, bombs[encoding]))
    async with (
        Client(base_url="https://x.test", transport=transport) as api,
        api.stream("GET", "/") as response,
    ):
        tracemalloc.start()
        try:
            total = 0
            async for piece in response.iter_bytes():
                total += len(piece)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    assert total == BOMB
    assert peak < 4 * MiB, peak


# -- 2. a path never leaves the base origin -------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/http://evil.com/x",
        "/https://evil.com/x",
        "/ //evil.com/steal",
        "/ https://evil.com/steal",
        "http://evil.com/x",
        "https://evil.com/x",
        "//evil.com/x",
        "///evil.com/x",
        "/a/../../x",
        "/..",
        "/./x",
        "/a/%2e%2e/x",
        "/%2E/x",
        "/a\\b",
        "\\\\evil.com\\x",
        "mailto:x@evil.com",
    ],
)
async def test_a_path_cannot_leave_the_base(path: str) -> None:
    transport = Canned(OK)
    async with Client(
        base_url="https://api.test/v1",
        headers={"x-api-key": "SECRET"},
        transport=transport,
    ) as api:
        refused: ValueError | None = None
        response = None
        try:
            response = await api.get(path)
        except ValueError as exc:
            refused = exc
    if refused is not None:
        assert "derive" in str(refused)
        assert transport.sent == []
        return
    assert response is not None
    assert response.url.startswith("https://api.test/v1/")
    assert transport.sent[0].split(b"\r\n")[1] == b"host: api.test"


async def test_paths_join_under_the_base_path() -> None:
    transport = Canned(OK)
    async with Client(base_url="https://api.test/v1/", transport=transport) as api:
        assert (await api.get("/books")).url == "https://api.test/v1/books"
        assert (await api.get("books/1")).url == "https://api.test/v1/books/1"
        assert (await api.get("")).url == "https://api.test/v1/"
        with pytest.raises(ValueError, match="derive"):
            await api.get("//other.test/x")


async def test_without_base_url_the_url_is_absolute() -> None:
    async with Client(transport=Canned(OK)) as api:
        assert (await api.get("https://a.test/x")).url == "https://a.test/x"
        with pytest.raises(ValueError, match="absolute"):
            await api.get("a.test/x")


def redirect_to(location: str) -> bytes:
    return (
        b"HTTP/1.1 302 Found\r\nlocation: %s\r\ncontent-length: 0\r\n\r\n"
        % location.encode()
    )


async def test_default_headers_stay_with_the_base_origin() -> None:
    transport = Canned(redirect_to("https://other.test/x"), OK)
    async with Client(
        base_url="https://api.test",
        headers={"x-api-key": "SECRET", "x-default": "1"},
        follow_redirects=True,
        transport=transport,
    ) as api:
        await api.get(
            "/", headers={"x-call": "2", "authorization": "Bearer t", "cookie": "a=1"}
        )
    first, second = transport.sent
    assert b"x-api-key: SECRET" in first
    assert b"host: other.test" in second
    assert b"x-api-key" not in second
    assert b"x-default" not in second
    assert b"x-call: 2" in second
    assert b"authorization" not in second
    assert b"cookie" not in second


async def test_credentials_drop_when_only_the_port_changes() -> None:
    transport = Canned(redirect_to("https://api.test:8443/x"), OK)
    async with Client(
        base_url="https://api.test", follow_redirects=True, transport=transport
    ) as api:
        await api.get("/", headers={"authorization": "Bearer t"})
    assert b"authorization" in transport.sent[0]
    assert b"host: api.test:8443" in transport.sent[1]
    assert b"authorization" not in transport.sent[1]


async def test_a_callers_user_agent_is_kept() -> None:
    transport = Canned(OK)
    async with Client(base_url="https://a.test", transport=transport) as api:
        await api.get("/", headers={"user-agent": "mine/1"})
    assert b"user-agent: mine/1\r\n" in transport.sent[0]
    assert transport.sent[0].count(b"user-agent") == 1


# -- 3. an async body is under the deadlines --------------------------------------


async def stalls() -> AsyncIterator[bytes]:
    yield b"start"
    await asyncio.Event().wait()
    yield b"never"


async def test_a_stalled_upload_times_out() -> None:
    loop = asyncio.get_running_loop()
    async with Client(base_url="https://a.test", transport=Canned(OK)) as api:
        start = loop.time()
        with pytest.raises(TimeoutError):
            await api.post("/", content=stalls(), timeout=0.3)
        assert loop.time() - start == pytest.approx(0.3, abs=0.05)


async def test_a_stalled_upload_meets_the_stall_timeout() -> None:
    app = App()

    async def sink(c: Context, w: Writer) -> None:
        w.text(str(len(await c.req.body())))

    app.add(Route("POST /"), sink)
    loop = asyncio.get_running_loop()
    transport = AppTransport(app)
    async with Client(base_url="https://a.test", transport=transport) as api:
        start = loop.time()
        with pytest.raises(TimeoutError, match="stall"):
            async with api.stream("POST", "/", content=stalls(), stall_timeout=0.5):
                pass
        assert loop.time() - start == pytest.approx(0.5, abs=0.05)


async def test_an_async_body_of_non_bytes_is_refused() -> None:
    async def numbers() -> AsyncIterator[bytes]:
        yield 5  # type: ignore[misc]

    async with Client(base_url="https://a.test", transport=Canned(OK)) as api:
        with pytest.raises(TypeError, match="bytes"):
            await api.post("/", content=numbers())


# -- 4. leaving a stream never waits without limit -------------------------------


def deaf_app(state: dict[str, asyncio.Task]) -> App:
    app = App()

    async def deaf(_c: Context, w: Writer) -> None:
        state["task"] = asyncio.current_task()  # type: ignore[assignment]
        w.write_headers(200)
        w.write(b"x")
        while True:  # ignores the disconnect
            await asyncio.sleep(3600)

    app.add(Route("GET /"), deaf)
    return app


async def test_leaving_a_stream_is_bounded_without_a_timeout() -> None:
    state: dict[str, asyncio.Task] = {}
    loop = asyncio.get_running_loop()
    async with Client(
        base_url="https://a.test", transport=AppTransport(deaf_app(state)), timeout=None
    ) as api:
        start = loop.time()
        async with api.stream("GET", "/") as response:
            assert await anext(response.iter_bytes()) == b"x"
        assert loop.time() - start <= 5.5
    assert state["task"].done()


async def test_a_stall_error_is_reported_at_once() -> None:
    state: dict[str, asyncio.Task] = {}
    loop = asyncio.get_running_loop()
    async with Client(
        base_url="https://a.test", transport=AppTransport(deaf_app(state)), timeout=1.5
    ) as api:
        start = loop.time()
        with pytest.raises(TimeoutError, match="stall"):
            async with api.stream("GET", "/", stall_timeout=0.2) as response:
                await response.body()
        assert loop.time() - start == pytest.approx(0.2, abs=0.05)
    assert state["task"].done()


async def test_an_outer_cancel_ends_the_handler() -> None:
    state: dict[str, asyncio.Task] = {}
    reading = asyncio.Event()

    async def reader(api: Client) -> None:
        async with api.stream("GET", "/") as response:
            async for _ in response.iter_bytes():
                reading.set()

    async with Client(
        base_url="https://a.test", transport=AppTransport(deaf_app(state)), timeout=None
    ) as api:
        task = asyncio.create_task(reader(api))
        await reading.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert state["task"].done()


# -- 5. multipart cannot carry a header line --------------------------------------


@pytest.mark.parametrize(
    "files",
    [
        {"f": ("a.txt", b"x", "text/plain\r\nX-Injected: yes")},
        {"f": ("a.txt", b"x", "text/plain\nX-Injected: yes")},
        {"f": ("a.txt", b"x", "text/plain\x00")},
        {"f\x01": ("a.txt", b"x")},
        {"f": ("a\x7f.txt", b"x")},
    ],
)
async def test_multipart_refuses_control_characters(files) -> None:
    transport = Canned(OK)
    async with Client(base_url="https://a.test", transport=transport) as api:
        with pytest.raises(ValueError, match="control"):
            await api.post("/", files=files)
    assert transport.sent == []


# -- 7, 8. cookies -------------------------------------------------------------------


async def test_an_absurd_max_age_never_raises() -> None:
    setter = (
        b"HTTP/1.1 204 No Content\r\nset-cookie: a=1; Max-Age=" + b"9" * 400 + b"\r\n"
        b"set-cookie: b=1; Expires=Fri, 01 Jan 99999 00:00:00 GMT\r\n"
        b"set-cookie: c=1; Max-Age=nope\r\n\r\n"
    )
    jar = CookieJar()
    async with Client(transport=Canned(setter), cookies=jar) as api:
        await api.get("https://a.test/")
    assert "c" not in jar or jar["c"] == "1"


async def test_http_cannot_overwrite_or_delete_a_secure_cookie() -> None:
    jar = CookieJar()
    secure_set = b"HTTP/1.1 204 No Content\r\nset-cookie: s=secret; Secure\r\n\r\n"
    async with Client(transport=Canned(secure_set), cookies=jar) as api:
        await api.get("https://shop.test/")
    for line in (b"s=evil", b"s=; Max-Age=0", b"s=evil; Domain=shop.test"):
        answer = b"HTTP/1.1 204 No Content\r\nset-cookie: " + line + b"\r\n\r\n"
        async with Client(transport=Canned(answer), cookies=jar) as api:
            await api.get("http://shop.test/")
        assert dict(jar) == {"s": "secret"}


async def test_a_callers_cookie_header_is_kept_and_extended() -> None:
    jar = CookieJar()
    jar.set("j", "1", domain="a.test")
    transport = Canned(OK)
    async with Client(transport=transport, cookies=jar) as api:
        await api.get(
            "https://a.test/", headers={"cookie": "mine=1"}, cookies={"c": "2"}
        )
    assert b"cookie: mine=1; j=1; c=2\r\n" in transport.sent[0]


# -- 9. gzip members -------------------------------------------------------------------


async def test_concatenated_gzip_members_decode_in_full() -> None:
    body = gzip.compress(b"one") + gzip.compress(b"two")
    async with Client(transport=Canned(encoded(b"gzip", body))) as api:
        assert (await api.get("https://a.test/")).content == b"onetwo"


@pytest.mark.parametrize("tail", [b"GARBAGE", b"\x1f", b"\x1f\x8b\x08\x00"])
async def test_bytes_after_a_gzip_member_fail(tail: bytes) -> None:
    body = gzip.compress(b"one") + tail
    async with Client(transport=Canned(encoded(b"gzip", body))) as api:
        with pytest.raises(ProtocolError, match="gzip"):
            await api.get("https://a.test/")


# -- 10. the whole head is bounded ----------------------------------------------------


def parse(*pieces: bytes, max_header_bytes: int = 64 * 1024) -> ClientProtocol:
    protocol = ClientProtocol(
        asyncio.get_running_loop(), max_header_bytes=max_header_bytes
    )
    protocol.connection_made(Sink())
    protocol.send_request(b"GET", b"/", b"h", Headers())
    for piece in pieces:
        protocol.data_received(piece)
        if protocol.failure is not None:
            break
    return protocol


async def test_a_long_reason_phrase_fails() -> None:
    protocol = parse(b"HTTP/1.1 200 ", *[b"x" * 1024] * 100, max_header_bytes=8192)
    assert protocol.failure is not None
    assert "max_header_bytes" in protocol.failure


async def test_endless_interim_responses_fail() -> None:
    protocol = parse(*[b"HTTP/1.1 100 Continue\r\n\r\n"] * 11)
    assert protocol.failure is not None
    assert "1xx" in protocol.failure


async def test_ten_interim_responses_are_fine() -> None:
    protocol = parse(*[b"HTTP/1.1 100 Continue\r\n\r\n"] * 10, OK)
    assert protocol.failure is None
    assert protocol.done


@pytest.mark.parametrize(
    "line",
    [b"5;" + b"e" * 20_000, b"5;a=" + b"v" * 20_000],
)
async def test_long_chunk_extensions_fail(line: bytes) -> None:
    head = b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\n"
    pieces = [head] + [line[i : i + 1000] for i in range(0, len(line), 1000)]
    protocol = parse(*pieces)
    assert protocol.failure is not None
    assert "chunk" in protocol.failure


async def test_leading_zeros_of_a_chunk_size_hold_no_memory() -> None:
    """Zeros before a chunk size are read and dropped: they cost the server
    bytes, as a body does, and the client nothing. The deadline ends them."""
    head = b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\n"
    protocol = parse(head, b"0" * 200_000, b"5\r\nhello\r\n0\r\n\r\n")
    assert protocol.failure is None
    assert protocol.done
    assert protocol.buffered == 5


async def test_ordinary_chunk_extensions_pass() -> None:
    protocol = parse(
        b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\n",
        b"3;name=value\r\nabc\r\n0\r\n\r\n",
    )
    assert protocol.failure is None
    assert protocol.done


# -- minor: status, version, Transfer-Encoding ---------------------------------------


@pytest.mark.parametrize(
    "head",
    [
        b"HTTP/1.1 099 Low\r\ncontent-length: 0\r\n\r\n",
        b"HTTP/1.1 000 Zero\r\ncontent-length: 0\r\n\r\n",
        b"HTTP/2.0 200 OK\r\ncontent-length: 0\r\n\r\n",
        b"HTTP/0.9 200 OK\r\ncontent-length: 0\r\n\r\n",
        b"HTTP/1.2 200 OK\r\ncontent-length: 0\r\n\r\n",
        b"HTTP/1.1 200 OK\r\ntransfer-encoding: gzip\r\n\r\nabc",
        b"HTTP/1.1 200 OK\r\ntransfer-encoding: gzip, chunked\r\n\r\n0\r\n\r\n",
        b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked, chunked\r\n\r\n0\r\n\r\n",
        b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\ntransfer-encoding: chunked\r\n\r\n0\r\n\r\n",
    ],
)
async def test_bad_status_version_or_coding_fails(head: bytes) -> None:
    protocol = parse(head)
    assert protocol.failure is not None


async def test_transfer_encoding_chunked_in_any_case_passes() -> None:
    protocol = parse(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: Chunked\r\n\r\n0\r\n\r\n")
    assert protocol.failure is None


# -- 11. the query is kept byte for byte ------------------------------------------------


@pytest.mark.parametrize(
    ("path", "params", "expected"),
    [
        ("/a?flag", None, "/a?flag"),
        ("/a?x=%7E&y=a/b", None, "/a?x=%7E&y=a/b"),
        ("/a?x=1&x=2", {"y": "a b"}, "/a?x=1&x=2&y=a+b"),
        ("/a", [("k", "v/w")], "/a?k=v%2Fw"),
        ("/a?q=café x", None, "/a?q=caf%C3%A9%20x"),
    ],
)
async def test_the_query_is_kept_as_written(path: str, params, expected: str) -> None:
    transport = Canned(OK)
    async with Client(base_url="https://a.test", transport=transport) as api:
        response = await api.get(path, params=params)
    assert response.url == "https://a.test" + expected
    assert transport.sent[0].startswith(b"GET " + expected.encode() + b" HTTP/1.1")


# -- minor: IDNA2003 and IDNA2008 differ ------------------------------------------------


@pytest.mark.parametrize("host", ["faß.de", "σος.gr", "a‍b.test", "a‌b.test"])
async def test_hosts_the_two_idna_standards_map_differently_are_refused(
    host: str,
) -> None:
    async with Client(transport=Canned(OK)) as api:
        with pytest.raises(ValueError, match="xn--"):
            await api.get(f"https://{host}/")


# -- second review ----------------------------------------------------------------


@pytest.mark.parametrize(
    "fields",
    [
        [b"chunked,"],
        [b"chunked, "],
        [b"chunked,,"],
        [b"chunked ,"],
        [b",chunked"],
        [b"chunked", b"chunked"],
        [b"chunked", b""],
        [b""],
        [b"chunked;q=1"],
        [b"chunked\t"],
    ],
)
async def test_transfer_encoding_must_be_exactly_chunked(fields: list[bytes]) -> None:
    head = b"HTTP/1.1 200 OK\r\n" + b"".join(
        b"transfer-encoding: " + f + b"\r\n" for f in fields
    )
    protocol = parse(head + b"\r\n5\r\nhello\r\n0\r\n\r\n")
    assert protocol.failure is not None


@pytest.mark.parametrize("value", [b"chunked", b"Chunked", b"  CHUNKED  "])
async def test_transfer_encoding_chunked_with_spaces_or_case_passes(
    value: bytes,
) -> None:
    protocol = parse(
        b"HTTP/1.1 200 OK\r\ntransfer-encoding: "
        + value
        + b"\r\n\r\n5\r\nhello\r\n0\r\n\r\n"
    )
    assert protocol.failure is None
    assert protocol.done


HEAD_CHUNKED = b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\n"


@pytest.mark.parametrize(
    "body",
    [
        b"0" * 20_000 + b"5\r\nhello\r\n0\r\n\r\n",
        b"5;" + b"e" * 20_000 + b"\r\nhello\r\n0\r\n\r\n",
        b"0" * 16_000 + b"5\r\nhello\r\n0\r\n\r\n",
        b"5\r\nhello\r\n" + b"0" * 17_000 + b"3\r\nabc\r\n0\r\n\r\n",
        b"5;a=b\r\nhello\r\n0\r\n\r\n",
    ],
)
async def test_the_chunk_line_outcome_does_not_depend_on_packets(body: bytes) -> None:
    data = HEAD_CHUNKED + body
    outcomes = []
    for packets in (
        [data],
        [data[: len(data) // 2], data[len(data) // 2 :]],
        [data[i : i + 1] for i in range(len(data))],
    ):
        protocol = parse(*packets)
        outcomes.append((protocol.failure is None, protocol.done))
    assert len(set(outcomes)) == 1, outcomes


@pytest.mark.parametrize(
    "base_url",
    [
        "https://api.example.com/v1?key=1",
        "https://api.example.com/v1#f",
        "https://a.test/?",
    ],
)
def test_a_base_url_with_a_query_or_fragment_is_refused(base_url: str) -> None:
    with pytest.raises(ValueError, match="params="):
        Client(base_url=base_url, transport=Canned(OK))


async def test_a_handler_that_ignores_cancellation_cannot_hang_the_exit() -> None:
    stop = asyncio.Event()

    async def stubborn(_c: Context, w: Writer) -> None:
        w.write_headers(200)
        w.write(b"x")
        while not stop.is_set():
            with contextlib.suppress(asyncio.CancelledError):  # ignores cancellation
                await asyncio.sleep(1)

    app = App()
    app.add(Route("GET /"), stubborn)
    loop = asyncio.get_running_loop()
    async with Client(
        base_url="https://a.test", transport=AppTransport(app), timeout=1.0
    ) as api:
        start = loop.time()
        with pytest.raises(RuntimeError, match="ignored cancellation") as info:
            async with api.stream("GET", "/") as response:
                assert await anext(response.iter_bytes()) == b"x"
        assert "stubborn" in str(info.value)
        assert loop.time() - start < 10
    stop.set()
    await asyncio.sleep(1.5)
