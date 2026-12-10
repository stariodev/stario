"""Fixes from the review of the client audit, each with a test that failed before it.

- Eviction from a full jar never lets an insecure response push out a
  `Secure` cookie (and then set its own).
- A charset is used when Python has a text codec for it; UTF-16 and UTF-32
  read with or without a BOM, whole and in steps.
- `Response.cookies` reads `Set-Cookie` as the jar does; `TestClient`'s
  responses keep the 5.9 reading.
- Storing a response's cookies is linear in the jar and the lines.
- A cookie value with a control character is ignored; `Domain=..x` is too.
- Bytes nobody asked for spend a connection; a late CR or LF before the
  next status line is skipped (a bounded number), so no request fails.
- An invalid host's error has no query string.
- `Content-Encoding: deflate` accepts raw deflate as well as zlib.
"""

from __future__ import annotations

import asyncio
import time
import zlib

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from stario import App, Context, Route, Writer
from stario.http.client import Client, ProtocolError
from stario.http.client._cookies import (
    MAX_COOKIES,
    MAX_PER_DOMAIN,
    CookieJar,
    serialize_cookie_header,
    set_cookie_values,
)
from stario.http.client._models import _charset, _Decoder, text_decoder
from stario.http.client._url import absolute_url
from stario.http.headers import Headers
from stario.testing import TestClient

# -- eviction keeps Secure cookies from insecure responses -----------------------


def _sid(jar: CookieJar, host: str) -> list[str]:
    return [value for name, value in jar.cookies_for(host, "/", True) if name == "sid"]


def test_an_http_flood_cannot_evict_a_secure_cookie() -> None:
    jar = CookieJar()
    jar.store("example.com", "/", True, ["sid=secret; Secure; Path=/"])
    jar.store("example.com", "/", False, [f"f{i}=1" for i in range(MAX_PER_DOMAIN)])
    jar.store("example.com", "/", False, ["sid=attacker"])
    assert _sid(jar, "example.com") == ["secret"]
    assert sum(c.domain == "example.com" for c in jar._cookies) == MAX_PER_DOMAIN


def test_a_sibling_host_cannot_evict_a_secure_cookie() -> None:
    jar = CookieJar()
    jar.store("www.example.com", "/", True, ["sid=secret; Secure; Domain=example.com"])
    lines = [f"f{i}=1; Domain=example.com" for i in range(MAX_PER_DOMAIN)]
    jar.store(
        "evil.example.com", "/", False, [*lines, "sid=attacker; Domain=example.com"]
    )
    assert _sid(jar, "www.example.com") == ["secret"]


def test_the_global_limit_cannot_evict_a_secure_cookie() -> None:
    jar = CookieJar()
    jar.store("bank.example", "/", True, ["sid=secret; Secure"])
    for d in range(MAX_COOKIES // 150 + 2):
        jar.store(f"a{d}.evil", "/", False, [f"c{i}=1" for i in range(150)])
    jar.store("bank.example", "/", False, ["sid=attacker"])
    assert _sid(jar, "bank.example") == ["secret"]
    assert len(jar._cookies) == MAX_COOKIES


def test_an_insecure_cookie_is_dropped_when_only_secure_ones_could_go() -> None:
    jar = CookieJar()
    jar.store(
        "h.example", "/", True, [f"s{i}=1; Secure" for i in range(MAX_PER_DOMAIN)]
    )
    jar.store("h.example", "/", False, ["new=1"])
    names = {name for name, _ in jar.cookies_for("h.example", "/", True)}
    assert "new" not in names
    assert len(names) == MAX_PER_DOMAIN


def test_a_secure_response_evicts_insecure_cookies_first() -> None:
    jar = CookieJar()
    jar.store("h.example", "/", True, ["old=1; Secure"])
    jar.store("h.example", "/", True, [f"p{i}=1" for i in range(MAX_PER_DOMAIN - 1)])
    jar.store("h.example", "/", True, ["new=1; Secure"])
    names = [name for name, _ in jar.cookies_for("h.example", "/", True)]
    assert "old" in names
    assert "new" in names
    assert "p0" not in names


def test_expired_cookies_go_before_any_live_one() -> None:
    jar = CookieJar()
    jar.store("h.example", "/", True, ["keep=1"])
    jar.store("h.example", "/", True, [f"e{i}=1; Max-Age=1" for i in range(10)])
    jar.store("h.example", "/", True, [f"p{i}=1" for i in range(MAX_PER_DOMAIN - 11)])
    real = time.time
    try:
        time.time = lambda: real() + 5  # type: ignore[assignment]
        jar.store("h.example", "/", True, ["n1=1", "n2=1"])
        names = {name for name, _ in jar.cookies_for("h.example", "/", True)}
    finally:
        time.time = real  # type: ignore[assignment]
    assert "keep" in names
    assert {"n1", "n2"} <= names


# -- charsets ------------------------------------------------------------------


def _ct(charset: str) -> Headers:
    headers = Headers()
    headers.set("content-type", f"text/plain; charset={charset}")
    return headers


@pytest.mark.parametrize(
    ("charset", "expected"),
    [
        ("utf-16", "utf-16"),
        ("utf-16-le", "utf-16-le"),
        ("UTF-16BE", "utf-16-be"),
        ("utf-32", "utf-32"),
        ("latin-1", "iso8859-1"),
        ("windows-1250", "cp1250"),
        ("zlib", "utf-8"),
        ("hex", "utf-8"),
        ("base64", "utf-8"),
        ("rot13", "utf-8"),
        ("idna", "utf-8"),
        ("undefined", "utf-8"),
        ("punycode", "utf-8"),
        ("unicode_escape", "utf-8"),
        ("raw_unicode_escape", "utf-8"),
        ("nope", "utf-8"),
    ],
)
def test_a_charset_is_used_when_it_is_a_text_codec(charset: str, expected: str) -> None:
    assert _charset(_ct(charset)) == expected


@pytest.mark.parametrize(
    "encoding", ["utf-16", "utf-16-le", "utf-16-be", "utf-32", "utf-32-le"]
)
@pytest.mark.parametrize("bom", [True, False])
def test_utf16_and_utf32_read_whole_and_in_steps(encoding: str, bom: bool) -> None:
    text = "héllo\nwörld €\n"
    if bom or "-" in encoding:
        body = text.encode(encoding)
    else:  # no BOM: native order, as bytes.decode reads it
        body = text.encode(encoding + "-le")
    assert body.decode(encoding, errors="replace") == text
    for step in (len(body), 3, 1):
        decoder = text_decoder(encoding)
        out = "".join(
            decoder.decode(body[i : i + step]) for i in range(0, len(body), step)
        )
        out += decoder.decode(b"", final=True)
        assert out == text, step


async def test_a_utf16_body_reads_as_text_and_lines() -> None:
    body = "héllo\nwörld\n".encode("utf-16")

    async def handler(c: Context, w: Writer) -> None:
        w.respond(body, b"text/plain; charset=utf-16", 200)

    app = App()
    app.add(Route("GET /"), handler)
    async with TestClient(app) as client:
        assert (await client.get("/")).text == "héllo\nwörld\n"
        async with client.stream("GET", "/") as s:
            assert [line async for line in s.iter_lines()] == ["héllo", "wörld"]


# -- Response.cookies ------------------------------------------------------------


def test_response_cookies_read_one_cookie_per_line() -> None:
    lines = ["lang=en; session=stolen; Path=/", "a=b, c=d", 'q="x y"', "gone="]
    assert set_cookie_values(lines) == {"lang": "en", "a": "b, c=d", "q": "x y"}


async def test_testclient_responses_keep_the_5_9_reading() -> None:
    async def handler(c: Context, w: Writer) -> None:
        w.headers.add("set-cookie", "lang=en; session=stolen; Path=/")
        w.text("ok")

    app = App()
    app.add(Route("GET /"), handler)
    async with TestClient(app) as client:
        r = await client.get("/")
        assert r.cookies == {"lang": "en", "session": "stolen"}
        async with client.stream("GET", "/") as s:
            assert s.cookies == {"lang": "en", "session": "stolen"}
        assert client.cookies == {"lang": "en", "session": "stolen"}


# -- storing is linear -----------------------------------------------------------


def _store_time(lines: int) -> float:
    jar = CookieJar()
    for d in range(MAX_COOKIES // 150):
        jar.store(f"h{d}.example", "/", True, [f"c{i}=v" for i in range(150)])
    start = time.perf_counter()
    jar.store("evil.example", "/", True, [f"a{i}=1" for i in range(lines)])
    return time.perf_counter() - start


def test_storing_many_lines_into_a_full_jar_is_linear() -> None:
    small = min(_store_time(400) for _ in range(3))
    large = min(_store_time(3200) for _ in range(3))
    # 8 times the lines: linear is about 8 times, quadratic about 64.
    assert large < max(small * 20, 0.05)
    assert large < 0.5


# -- what the jar refuses ----------------------------------------------------------


@pytest.mark.parametrize("value", ["x\r\nX-Injected: 1", "x\x00y", "x\x01y", "x\x7fy"])
def test_a_value_with_a_control_character_is_ignored(value: str) -> None:
    jar = CookieJar()
    jar.store("h.example", "/", False, [f"a={value}", "b=1"])
    assert dict(jar) == {"b": "1"}
    assert set_cookie_values([f"a={value}"]) == {}


def test_a_tab_in_a_value_is_kept() -> None:
    jar = CookieJar()
    jar.store("h.example", "/", False, ["a=x\ty"])
    assert dict(jar) == {"a": "x\ty"}


@settings(max_examples=300, deadline=None)
@given(
    value=st.text(
        alphabet=st.sampled_from(
            ["a", "=", " ", "\t", "\r", "\n", "\x00", "\x1f", "\x7f"]
        ),
        max_size=10,
    )
)
def test_every_value_the_jar_keeps_can_go_back(value: str) -> None:
    jar = CookieJar()
    jar.store("h.example", "/", True, [f"a={value}"])
    for _name, wire in jar.cookies_for("h.example", "/", True):
        assert all(ch == "\t" or 0x20 <= ord(ch) != 0x7F for ch in wire)


def test_one_leading_dot_of_a_domain_is_dropped_and_no_more() -> None:
    jar = CookieJar()
    jar.store("a.example.com", "/", False, ["one=1; Domain=.example.com"])
    jar.store("a.example.com", "/", False, ["two=1; Domain=..example.com"])
    assert dict(jar) == {"one": "1"}
    assert jar._cookies[0].domain == "example.com"


def test_an_invalid_host_error_has_no_query() -> None:
    with pytest.raises(ValueError, match="Invalid host") as caught:
        absolute_url("http://ex ample.com/a?key=secret")
    assert "secret" not in str(caught.value)


# -- bytes nobody asked for --------------------------------------------------------

_RESPONSES = {
    "length": b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhello",
    "chunked": (
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
        b"5\r\nhello\r\n0\r\nX-T: 1\r\n\r\n"
    ),
    "204": b"HTTP/1.1 204 No Content\r\n\r\n",
    "304": b"HTTP/1.1 304 Not Modified\r\nContent-Length: 5\r\nETag: x\r\n\r\n",
    "head": b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\n",
    "1xx": (
        b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 103 Early Hints\r\nLink: </a>\r\n\r\n"
        b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"
    ),
    "extra-crlf": b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok\r\n",
}


async def _connections(kind: str, bytewise: bool, requests: int) -> int:
    opened = 0
    data = _RESPONSES[kind]

    async def handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        nonlocal opened
        opened += 1
        try:
            while True:
                await reader.readuntil(b"\r\n\r\n")
                if bytewise:
                    for i in range(len(data)):
                        writer.write(data[i : i + 1])
                        await writer.drain()
                        await asyncio.sleep(0)
                else:
                    writer.write(data)
                    await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        async with Client() as client:
            for _ in range(requests):
                call = client.head if kind == "head" else client.get
                await call(f"http://127.0.0.1:{port}/")
    finally:
        server.close()
    return opened


@pytest.mark.parametrize("kind", sorted(_RESPONSES))
async def test_every_request_succeeds_whole_and_byte_by_byte(kind: str) -> None:
    """Keep-alive cases reuse one connection; stray bytes never fail a request.

    An extra CRLF in the same packet as its response spends the connection.
    Byte by byte, it may come after the next request was written: then it
    is skipped before the next status line, and reuse depends on timing.
    """
    whole = await _connections(kind, False, 6)
    bytewise = await _connections(kind, True, 6)
    if kind == "extra-crlf":
        assert whole == 6
        assert 1 <= bytewise <= 6
    else:
        assert whole == bytewise == 1


async def _late_bytes(lead: bytes, bytewise: bool, method: str = "POST") -> int:
    """Two requests on one connection; `lead` arrives before the second response.

    The server writes `lead` only once the second request is in, so it comes
    after that request was written and before its status line.
    """
    opened = 0
    answer = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"

    async def handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        nonlocal opened
        opened += 1
        seen = 0
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                length = 0
                for line in head.split(b"\r\n"):
                    if line.lower().startswith(b"content-length:"):
                        length = int(line.split(b":")[1])
                await reader.readexactly(length)
                data = (lead if seen else b"") + answer
                seen += 1
                if bytewise:
                    for i in range(len(data)):
                        writer.write(data[i : i + 1])
                        await writer.drain()
                        await asyncio.sleep(0)
                else:
                    writer.write(data)
                    await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        async with Client() as client:
            url = f"http://127.0.0.1:{port}/"
            for _ in range(2):
                r = await client.request(method, url, content=b"body")
                assert r.text == "ok"
    finally:
        server.close()
    return opened


@pytest.mark.parametrize("bytewise", [False, True])
@pytest.mark.parametrize("lead", [b"\r\n", b"\n", b"\r\n\r\n"])
async def test_a_late_crlf_before_a_post_on_a_reused_connection_is_skipped(
    lead: bytes, bytewise: bool
) -> None:
    assert await _late_bytes(lead, bytewise) == 1


@pytest.mark.parametrize("bytewise", [False, True])
async def test_another_byte_before_the_status_line_fails(bytewise: bool) -> None:
    with pytest.raises(ProtocolError):
        await _late_bytes(b"x", bytewise)


async def test_a_flood_of_line_ends_before_the_status_line_is_bounded() -> None:
    with pytest.raises(ProtocolError, match="line-end bytes"):
        await _late_bytes(b"\r\n" * 10_000, False)
    assert await _late_bytes(b"\r\n" * 16, False) == 1


# -- raw deflate -----------------------------------------------------------------


def _raw_deflate(data: bytes, level: int = 6) -> bytes:
    c = zlib.compressobj(level, zlib.DEFLATED, -zlib.MAX_WBITS)
    return c.compress(data) + c.flush()


def _decode(encoded: bytes, cuts: list[int]) -> bytes | type[ProtocolError]:
    decoder = _Decoder("deflate")
    out = []
    try:
        start = 0
        for cut in [*sorted(c % (len(encoded) + 1) for c in cuts), len(encoded)]:
            decoder.push(encoded[start:cut])
            start = max(start, cut)
            while decoder.has_work:
                out.append(decoder.step())
        decoder.end()
    except ProtocolError:
        return ProtocolError
    return b"".join(out)


@settings(max_examples=300, deadline=None)
@given(
    data=st.binary(max_size=3000) | st.text(max_size=2000).map(str.encode),
    raw=st.booleans(),
    level=st.integers(0, 9),
    cuts=st.lists(st.integers(0, 5000), max_size=8),
)
def test_deflate_reads_zlib_and_raw_on_every_split(
    data: bytes, raw: bool, level: int, cuts: list[int]
) -> None:
    encoded = _raw_deflate(data, level) if raw else zlib.compress(data, level)
    assert _decode(encoded, cuts) == data
    assert _decode(encoded, list(range(len(encoded)))) == data  # byte by byte


@settings(max_examples=200, deadline=None)
@given(junk=st.binary(min_size=1, max_size=40), cuts=st.lists(st.integers(0, 50)))
def test_deflate_junk_has_one_outcome_on_every_split(
    junk: bytes, cuts: list[int]
) -> None:
    assert _decode(junk, cuts) == _decode(junk, [])


def test_deflate_keeps_the_decompression_limit() -> None:
    bomb = _raw_deflate(b"\0" * (8 * 1024 * 1024))
    decoder = _Decoder("deflate")
    decoder.push(bomb)
    piece = decoder.step()
    assert 0 < len(piece) <= 64 * 1024


async def test_a_raw_deflate_body_reads_through_the_client() -> None:
    body = _raw_deflate(b"hello " * 100)

    async def handler(c: Context, w: Writer) -> None:
        w.headers.set("content-encoding", "deflate")
        w.respond(body, b"text/plain", 200)

    app = App()
    app.add(Route("GET /"), handler)
    async with TestClient(app) as client:
        assert (
            await client.get("/", headers={"accept-encoding": "identity"})
        ).text == ("hello " * 100)


# -- RFC 6265 section 5.3: creation order and empty values -------------------------


def test_a_replaced_cookie_keeps_its_place_in_the_cookie_header() -> None:
    jar = CookieJar()
    jar.store("h.example", "/a/b", True, ["b=1; Path=/a/b"])
    jar.store("h.example", "/a/b", True, ["d=1; Path=/a/b"])
    jar.store("h.example", "/a/b", True, ["b=2; Path=/a/b"])
    assert jar.cookies_for("h.example", "/a/b", True) == [("b", "2"), ("d", "1")]
    assert list(jar) == ["b", "d"]


def test_a_replaced_cookie_is_still_the_oldest_when_the_jar_evicts() -> None:
    jar = CookieJar()
    jar.store("h.example", "/", True, ["first=1"])
    jar.store("h.example", "/", True, [f"c{i}=1" for i in range(MAX_PER_DOMAIN - 1)])
    jar.store("h.example", "/", True, ["first=2"])  # replaced: as old as before
    jar.store("h.example", "/", True, ["new=1"])
    names = [name for name, _ in jar.cookies_for("h.example", "/", True)]
    assert "first" not in names
    assert "c0" in names
    assert "new" in names
    assert len(names) == MAX_PER_DOMAIN


def test_a_replaced_cookie_that_gains_secure_is_evicted_as_secure() -> None:
    jar = CookieJar()
    jar.store("h.example", "/", True, ["s=1"])
    jar.store("h.example", "/", True, ["s=2; Secure"])
    jar.store("h.example", "/", True, [f"c{i}=1" for i in range(MAX_PER_DOMAIN - 1)])
    jar.store("h.example", "/", True, ["new=1"])
    names = [name for name, _ in jar.cookies_for("h.example", "/", True)]
    assert "s" in names  # non-Secure ones go first
    assert "c0" not in names


@pytest.mark.parametrize(("line", "wire"), [("a=", ""), ('a=""', '""')])
def test_an_empty_value_is_stored_not_deleted(line: str, wire: str) -> None:
    jar = CookieJar()
    jar.store("h.example", "/", True, ["a=1"])
    jar.store("h.example", "/", True, [line])
    assert dict(jar) == {"a": ""}
    sent = jar.cookies_for("h.example", "/", True)
    assert sent == [("a", wire)]
    assert serialize_cookie_header(dict(sent)) == f"a={wire}"


@pytest.mark.parametrize(
    "line",
    ["a=; Max-Age=0", "a=x; Max-Age=-1", "a=x; Expires=Wed, 09 Jun 2021 10:18:14 GMT"],
)
def test_only_an_expiry_in_the_past_deletes(line: str) -> None:
    jar = CookieJar()
    jar.store("h.example", "/", True, ["a=1", "b=1"])
    jar.store("h.example", "/", True, [line])
    assert dict(jar) == {"b": "1"}
