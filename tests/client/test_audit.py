"""The release audit of the client: its findings as tests, and properties.

Two halves. The first holds one test per finding of the audit (a server's
charset, long line streams, `Set-Cookie` lines, the size of the jar, origins
the pool forgot, addresses that do not answer). The second holds Hypothesis
properties over the parts a hostile peer or a careless caller reaches: the
response parser on any split, the request writer, URLs, cookies and
redirects, and HTTP/2 frames.

`STARIO_FUZZ=50` multiplies the examples of every property, for a long run
(for example under AddressSanitizer, built as `docs/free-threading.md` builds
for the thread sanitizer):

```bash
STARIO_FUZZ=50 uv run pytest --timeout 0 tests/client/test_audit.py
```
"""

from __future__ import annotations

import asyncio
import atexit
import os
import socket
import time
from typing import Any, cast
from urllib.parse import urlsplit

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

import stario.http.client._dial as dial_module
from stario.exceptions import StarioError
from stario.http.client import Client, ConnectError, Transport
from stario.http.client._cookies import (
    MAX_COOKIE_BYTES,
    MAX_COOKIES,
    MAX_PER_DOMAIN,
    CookieJar,
    parse_set_cookie,
    serialize_cookie_header,
)
from stario.http.client._errors import ClientError
from stario.http.client._h1 import wire_target
from stario.http.client._models import StatusError
from stario.http.client._url import (
    absolute_url,
    build_url,
    urllib_absolute_url,
)
from stario.http.headers import Headers
from stario_cython.client import ClientProtocol, split_plain
from tests.client import h2peer as h2
from tests.client.h2peer import Peer
from tests.client.helpers import Canned
from tests.client.net import TIMER_SLACK, Raw, free_port, serve_raw

FUZZ = max(1, int(os.environ.get("STARIO_FUZZ", "1")))


def examples(count: int) -> int:
    return count * FUZZ


PROPERTY = settings(
    max_examples=examples(300),
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)


def answer(head: bytes, body: bytes = b"") -> bytes:
    return b"HTTP/1.1 " + head + b"\r\ncontent-length: %d\r\n\r\n" % len(body) + body


# == findings ====================================================================


@pytest.mark.parametrize(
    "charset",
    [
        b"bogus",
        b"zlib",
        b"hex",
        b"idna",
        b"undefined",
        b"rot13",
        b"\xff\xfe",
        b"x" * 500,
    ],
)
async def test_a_charset_python_cannot_use_reads_as_utf8(charset: bytes) -> None:
    """The charset is the server's word: it never raises out of `text`."""
    head = b"500 Oops\r\ncontent-type: text/plain; charset=" + charset
    client = Client(transport=Canned(answer(head, "zażółć\n".encode())))
    response = await client.get("http://h/")
    assert response.text == "zażółć\n"
    with pytest.raises(StatusError) as info:
        response.raise_for_status()
    assert "zażółć" not in str(info.value)  # the body stays on `exc.response`
    assert info.value.response.text == "zażółć\n"
    async with client.stream("GET", "http://h/") as streamed:
        assert [line async for line in streamed.iter_lines()] == ["zażółć"]


@pytest.mark.parametrize("charset", [b'"iso-8859-2"', b"'ISO-8859-2'", b"latin2"])
async def test_a_known_charset_is_used_quoted_or_not(charset: bytes) -> None:
    head = b"200 OK\r\ncontent-type: text/plain; charset=" + charset
    client = Client(transport=Canned(answer(head, "zażółć".encode("iso-8859-2"))))
    assert (await client.get("http://h/")).text == "zażółć"


async def test_iter_lines_reads_each_character_once() -> None:
    """Many short lines in one piece, and one long line in many pieces, are linear."""

    async def seconds(body: bytes) -> float:
        client = Client(transport=Canned(answer(b"200 OK", body)), timeout=None)
        started = time.perf_counter()
        async with client.stream("GET", "http://h/") as response:
            async for _ in response.iter_lines():
                pass
        return time.perf_counter() - started

    small = min([await seconds(b"12345678\n" * 20_000) for _ in range(3)])
    large = min([await seconds(b"12345678\n" * 160_000) for _ in range(3)])
    # 8 times the lines: linear is 8 times the time, quadratic 64 times.
    assert large < small * 24 + 0.05


@PROPERTY
@given(
    text=st.text(
        alphabet=st.sampled_from(["a", "b", "\n", "\r", "é", "€", " "]), max_size=60
    ),
    cuts=st.lists(st.integers(1, 7), max_size=30),
)
def test_iter_lines_is_the_same_on_every_split(text: str, cuts: list[int]) -> None:
    body = text.encode()
    pieces, at = [], 0
    for cut in cuts:
        pieces.append(body[at : at + cut])
        at += cut
    pieces.append(body[at:])
    chunked = b"".join(b"%x\r\n%s\r\n" % (len(p), p) for p in pieces if p)
    wire = b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\n" + chunked
    wire += b"0\r\n\r\n"

    async def run() -> tuple[list[str], list[str]]:
        whole = await Client(transport=Canned(answer(b"200 OK", body))).get("http://h/")
        client = Client(transport=Canned(wire))
        async with client.stream("GET", "http://h/") as response:
            streamed = [line async for line in response.iter_lines()]
        return [line async for line in whole.iter_lines()], streamed

    expected, streamed = asyncio.run(run())
    assert streamed == expected


async def test_an_empty_location_is_not_a_redirect() -> None:
    canned = Canned(answer(b"302 Found\r\nlocation: "), answer(b"200 OK"))
    client = Client(transport=canned, follow_redirects=True)
    response = await client.post("http://h/a", json={"a": 1})
    assert response.status_code == 302
    assert len(canned.sent) == 1


# -- cookies -------------------------------------------------------------------


def test_one_set_cookie_line_is_one_cookie() -> None:
    """What follows the first `;` is attributes, never a second cookie."""
    assert parse_set_cookie("lang=en; session=stolen; Path=/x") == (
        "lang",
        "en",
        {"session": "stolen", "path": "/x"},
    )
    jar = CookieJar()
    jar.store("shop.example", "/", True, ["lang=en; session=stolen; Path=/"])
    assert dict(jar) == {"lang": "en"}


@pytest.mark.parametrize(
    "value",
    ['{"a":1,"b":[2]}', "a b c", "x=y=z", "caf\xe9", '"quoted value"', "a,b", ""],
)
def test_a_cookie_value_goes_back_as_the_server_wrote_it(value: str) -> None:
    jar = CookieJar()
    jar.store("api.example", "/", True, [f"sid={value}; Path=/; Secure"])
    jar.store("api.example", "/", True, ["other=1"])
    pairs = dict(jar.cookies_for("api.example", "/", True))
    if value == "":
        assert pairs["sid"] == ""  # an empty value is stored (RFC 6265 5.3)
    assert serialize_cookie_header(pairs) == f"sid={value}; other=1"


def test_names_the_client_could_not_send_are_ignored() -> None:
    jar = CookieJar()
    jar.store(
        "h.example",
        "/",
        True,
        ["a b=1", "=1", "novalue", "path=1", "expires=1", "b\x7f=1", "é=1", "ok=1"],
    )
    assert dict(jar) == {"ok": "1"}
    assert serialize_cookie_header(dict(jar.cookies_for("h.example", "/", True)))


def test_the_jar_is_bounded() -> None:
    jar = CookieJar()
    jar.store("h.example", "/", True, ["big=" + "v" * MAX_COOKIE_BYTES])
    assert len(jar) == 0
    for i in range(MAX_PER_DOMAIN + 50):
        jar.store("one.example", "/", True, [f"c{i}=v"])
    names = [name for name, _ in jar.cookies_for("one.example", "/", True)]
    assert len(names) == MAX_PER_DOMAIN
    assert names[0] == "c50"  # the oldest went
    for i in range(MAX_COOKIES):
        jar.store(f"h{i % 100}.example", "/", True, [f"c{i}=v"])
    assert len(jar._cookies) == MAX_COOKIES


def test_expired_cookies_leave_the_jar() -> None:
    jar = CookieJar()
    jar.store("h.example", "/", True, [f"c{i}=v; Max-Age=1" for i in range(20)])
    assert len(jar._cookies) == 20
    real = time.time
    try:
        time.time = lambda: real() + 5  # type: ignore[assignment]
        jar.store("h.example", "/", True, ["fresh=1"])
    finally:
        time.time = real  # type: ignore[assignment]
    assert [c.name for c in jar._cookies] == ["fresh"]


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="needs time.tzset")
def test_an_expires_date_without_a_zone_is_utc(monkeypatch: pytest.MonkeyPatch) -> None:
    # Local time five hours behind UTC: a date read as local time is off by
    # five hours here, whatever zone the run itself is in.
    monkeypatch.setenv("TZ", "EST5")
    time.tzset()
    try:
        _expires_without_a_zone()
    finally:
        monkeypatch.undo()
        time.tzset()


def _expires_without_a_zone() -> None:
    jar = CookieJar()
    jar.store("h.example", "/", True, ["a=1; Expires=Wed, 09 Jun 2021 10:18:14"])
    assert len(jar) == 0  # long past, in any zone
    cookie_time = time.strftime(
        "%a, %d %b %Y %H:%M:%S", time.gmtime(time.time() + 1800)
    )
    jar.store("h.example", "/", True, [f"b=1; Expires={cookie_time}"])
    (cookie,) = jar._cookies
    assert cookie.expires is not None
    assert abs(cookie.expires - (time.time() + 1800)) < 5


def test_delete_matches_a_domain_in_any_case() -> None:
    jar = CookieJar()
    jar.set("a", "1", domain="API.example")
    jar.delete("a", domain="Api.Example")
    assert len(jar) == 0


# -- the pool ------------------------------------------------------------------


async def _answer_ok(raw: Raw, reader: Any, writer: Any) -> None:
    while True:
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\n\r\nok")
        await writer.drain()


async def test_an_origin_with_no_connection_left_is_forgotten(no_leaks: None) -> None:
    """A program that calls many hosts keeps no entry for each of them."""
    transport = Transport(trust_env=False, idle_connection_timeout=1.0)
    client = Client(transport=transport)
    try:
        for scheme in ("http", "https", "http", "https"):
            with pytest.raises(ConnectError):
                await client.get(f"{scheme}://127.0.0.1:{free_port()}/")
        state = transport._state()
        assert (len(state.destinations), len(state.kinds), len(state.open)) == (0, 0, 0)
        assert not state.dialing
        assert not state.waiters
        async with serve_raw(_answer_ok) as raw, serve_raw(_answer_ok) as other:
            for port in (raw.port, other.port):
                assert (await client.get(f"http://127.0.0.1:{port}/")).text == "ok"
            assert (len(state.destinations), len(state.kinds)) == (2, 2)
            await asyncio.sleep(3.0)  # past idle_connection_timeout
            assert (len(state.destinations), len(state.kinds), len(state.live)) == (
                0,
                0,
                0,
            )
            assert not state.waiters
            assert not state.idle
            # A forgotten origin is simply dialed again.
            assert (await client.get(f"http://127.0.0.1:{raw.port}/")).text == "ok"
    finally:
        await transport.aclose()


# -- addresses that do not answer ---------------------------------------------


class _FakeTransport:
    def __init__(self, address: str) -> None:
        self.address = address
        self.aborted = False

    def abort(self) -> None:
        self.aborted = True


class _Attempts:
    """Stands in for `dial._connect`: each address hangs, fails or connects."""

    def __init__(self, plan: dict[str, str]) -> None:
        self.plan = plan
        self.started: list[str] = []
        self.cancelled: list[str] = []
        self.opened: list[_FakeTransport] = []
        self.release = asyncio.Event()

    async def __call__(self, loop: Any, family: int, address: str, port: int) -> Any:
        self.started.append(address)
        how = self.plan[address]
        try:
            if how == "hang":
                await asyncio.Event().wait()
            if how == "late":
                await self.release.wait()
            if how == "fail":
                raise ConnectionRefusedError(61, "Connection refused")
            if how == "slow":
                await asyncio.sleep(0.1)
        except asyncio.CancelledError:
            self.cancelled.append(address)
            raise
        transport = _FakeTransport(address)
        self.opened.append(transport)
        return transport, dial_module._Dial(loop), address


def _plan(
    monkeypatch: pytest.MonkeyPatch, plan: dict[str, str], families: Any = None
) -> _Attempts:
    attempts = _Attempts(plan)

    async def resolve(loop: Any, host: str, port: int, span: Any) -> Any:
        return [(families[a] if families else socket.AF_INET, a) for a in plan]

    monkeypatch.setattr(dial_module, "_resolve", resolve)
    monkeypatch.setattr(dial_module, "_connect", attempts)
    return attempts


async def test_an_address_that_does_not_answer_gives_way_to_the_next(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One dead address does not use up connect_timeout (RFC 8305)."""
    attempts = _plan(monkeypatch, {"10.0.0.1": "hang", "10.0.0.2": "ok"})
    loop = asyncio.get_running_loop()
    started = loop.time()
    transport, _ = await dial_module._tcp(loop, "two.test", 80, None)
    assert transport.address == "10.0.0.2"  # type: ignore[attr-defined]
    assert loop.time() - started == pytest.approx(dial_module.ATTEMPT_DELAY)
    await asyncio.sleep(0)
    assert attempts.cancelled == ["10.0.0.1"]
    assert len(asyncio.all_tasks()) == 1


async def test_a_failed_address_gives_way_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = _plan(
        monkeypatch, {"10.0.0.1": "fail", "10.0.0.2": "fail", "10.0.0.3": "ok"}
    )
    loop = asyncio.get_running_loop()
    started = loop.time()
    transport, _ = await dial_module._tcp(loop, "three.test", 80, None)
    assert transport.address == "10.0.0.3"  # type: ignore[attr-defined]
    assert loop.time() == started
    assert attempts.started == ["10.0.0.1", "10.0.0.2", "10.0.0.3"]


async def test_every_address_failing_names_each(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _plan(monkeypatch, {"10.0.0.1": "fail", "10.0.0.2": "fail"})
    with pytest.raises(ConnectError) as caught:
        await dial_module._tcp(asyncio.get_running_loop(), "none.test", 80, None)
    assert "10.0.0.1: Connection refused; 10.0.0.2: Connection refused" in str(
        caught.value
    )


async def test_a_slow_first_address_still_wins_and_the_second_is_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = _plan(monkeypatch, {"10.0.0.1": "late", "10.0.0.2": "late"})
    loop = asyncio.get_running_loop()
    task = loop.create_task(dial_module._tcp(loop, "both.test", 80, None))
    await asyncio.sleep(dial_module.ATTEMPT_DELAY * 3)
    assert attempts.started == ["10.0.0.1", "10.0.0.2"]
    attempts.release.set()  # both connect in the same turn of the loop
    transport, _ = await task
    await asyncio.sleep(0)
    assert len(attempts.opened) == 2
    assert [t.aborted for t in attempts.opened if t is not transport] == [True]
    assert not transport.aborted  # type: ignore[attr-defined]
    assert len(asyncio.all_tasks()) == 1


async def test_cancelling_a_dial_ends_every_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = _plan(monkeypatch, {"10.0.0.1": "hang", "10.0.0.2": "hang"})
    loop = asyncio.get_running_loop()
    task = loop.create_task(dial_module._tcp(loop, "hung.test", 80, None))
    await asyncio.sleep(dial_module.ATTEMPT_DELAY * 3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)
    assert sorted(attempts.cancelled) == ["10.0.0.1", "10.0.0.2"]
    assert len(asyncio.all_tasks()) == 1


async def test_the_connect_timeout_covers_the_whole_race(
    monkeypatch: pytest.MonkeyPatch, no_leaks: None
) -> None:
    attempts = _plan(monkeypatch, {"10.0.0.1": "hang", "10.0.0.2": "hang"})
    transport = Transport(trust_env=False, connect_timeout=2.0)
    client = Client(transport=transport)
    loop = asyncio.get_running_loop()
    started = loop.time()
    with pytest.raises(TimeoutError, match="connect_timeout"):
        await client.get("http://hung.test/")
    assert 2.0 - TIMER_SLACK <= loop.time() - started <= 3.1  # at most one tick late
    await asyncio.sleep(0)
    assert sorted(attempts.cancelled) == ["10.0.0.1", "10.0.0.2"]
    await transport.aclose()


def test_address_families_take_turns() -> None:
    v6, v4 = socket.AF_INET6, socket.AF_INET
    mixed: list[tuple[int, str]] = [
        (v6, "a"),
        (v6, "b"),
        (v6, "c"),
        (v4, "1"),
        (v4, "2"),
    ]
    assert [a for _, a in dial_module._interleave(mixed)] == ["a", "1", "b", "2", "c"]
    same: list[tuple[int, str]] = [(v4, "1"), (v4, "2")]
    assert dial_module._interleave(same) is same


async def test_a_real_connection_through_the_race(
    monkeypatch: pytest.MonkeyPatch, no_leaks: None
) -> None:
    """A refused address, then the real one: the request goes through."""
    async with serve_raw(_answer_ok) as raw:

        async def resolve(loop: Any, host: str, port: int, span: Any) -> Any:
            return [(socket.AF_INET6, "::1"), (socket.AF_INET, "127.0.0.1")]

        monkeypatch.setattr(dial_module, "_resolve", resolve)
        transport = Transport(trust_env=False)
        try:
            response = await Client(transport=transport).get(
                f"http://two.test:{raw.port}/"
            )
            assert response.text == "ok"
        finally:
            await transport.aclose()


# == properties ==================================================================

# -- the response parser ---------------------------------------------------------

_LOOP: asyncio.AbstractEventLoop | None = None


def _loop() -> asyncio.AbstractEventLoop:
    """A loop that never runs: `ClientProtocol` only asks it for futures."""
    global _LOOP
    if _LOOP is None:
        _LOOP = asyncio.new_event_loop()
        atexit.register(_LOOP.close)
    return _LOOP


class _Sink:
    def __init__(self) -> None:
        self.closed = False

    def write(self, data: Any) -> None:
        pass

    def close(self) -> None:
        self.closed = True

    def abort(self) -> None:
        self.closed = True

    def is_closing(self) -> bool:
        return self.closed

    def get_write_buffer_size(self) -> int:
        return 0


def _outcome(pieces: list[bytes], *, head: bool) -> tuple[Any, ...]:
    """Everything a caller can see of one response fed in `pieces`."""
    protocol = ClientProtocol(_loop(), max_header_bytes=2048)
    protocol.connection_made(cast(Any, _Sink()))
    protocol.send_request(
        b"HEAD" if head else b"GET", b"/", b"h", Headers(), None, False, head
    )
    body = bytearray()
    for piece in pieces:
        protocol.data_received(piece)
        while (chunk := protocol.read()) is not None:
            body += chunk
    reusable = protocol.reusable  # before the close: could it take a request?
    protocol.connection_lost(None)
    while (chunk := protocol.read()) is not None:
        body += chunk
    headers = protocol.headers
    return (
        protocol.status_code,
        protocol.http_version,
        list(headers.unsafe_items()) if headers is not None else None,
        bytes(body),
        protocol.failure,
        protocol.done,
        reusable,
    )


_HEADER_LINES = st.sampled_from(
    [
        b"content-length: 5",
        b"content-length: 0",
        b"content-length: 5, 5",
        b"content-length: +5",
        b"content-length: 99999999999999999999",
        b"Content-Length : 5",
        b"transfer-encoding: chunked",
        b"transfer-encoding: gzip, chunked",
        b"transfer-encoding: chunked, identity",
        b"Transfer-Encoding:\tchunked ",
        b"transfer-encoding: xchunked",
        b"connection: close",
        b"connection: keep-alive",
        b"x: " + b"v" * 700,
        b"x-" + b"n" * 300 + b": 1",
        b"set-cookie: a=1",
        b" folded: 1",
        b"no-colon",
        b"bad name: 1",
        b"x: a\x00b",
        b"x: caf\xe9",
        b"upgrade: h2c",
        b"content-encoding: gzip",
    ]
)
_STATUS_LINES = st.sampled_from(
    [
        b"HTTP/1.1 200 OK",
        b"HTTP/1.1 204 No Content",
        b"HTTP/1.1 304 Not Modified",
        b"HTTP/1.0 200 OK",
        b"HTTP/1.1 100 Continue",
        b"HTTP/1.1 101 Switching Protocols",
        b"HTTP/1.1 103 Early Hints",
        b"HTTP/1.1 200",
        b"HTTP/1.1 99 Low",
        b"HTTP/1.1 1000 High",
        b"HTTP/2.0 200 OK",
        b"HTTP/1.1  200 OK",
        b"ICY 200 OK",
        b"HTTP/1.1 200 " + b"r" * 900,
    ]
)
_BODIES = st.sampled_from(
    [
        b"",
        b"hello",
        b"hello world, longer than the length",
        b"5\r\nhello\r\n0\r\n\r\n",
        b"5;ext=1\r\nhello\r\n0\r\nx-trailer: 1\r\n\r\n",
        b"5\r\nhello\r\n0\r\n\r\nHTTP/1.1 200 OK\r\ncontent-length: 1\r\n\r\nX",
        b"5\nhello\n0\n\n",
        b"0005\r\nhello\r\n00\r\n\r\n",
        b"ffffffffffffffffff\r\nhello",
        b"-5\r\nhello\r\n0\r\n\r\n",
        b"5\r\nhelloXX0\r\n\r\n",
        b"5;" + b"e" * 400 + b"\r\nhello\r\n0\r\n\r\n",
    ]
)
_NEWLINES = st.sampled_from([b"\r\n", b"\r\n", b"\r\n", b"\n", b"\r"])


@st.composite
def _responses(draw: st.DrawFn) -> bytes:
    out = bytearray()
    for _ in range(draw(st.integers(1, 3))):
        newline = draw(_NEWLINES)
        out += draw(_STATUS_LINES) + newline
        for line in draw(st.lists(_HEADER_LINES, max_size=5)):
            out += line + draw(_NEWLINES)
        out += newline
        out += draw(_BODIES)
    if draw(st.booleans()):
        at = draw(st.integers(0, len(out)))
        out[at:at] = draw(st.binary(max_size=3))
    return bytes(out)


def _cut(data: bytes, cuts: list[int]) -> list[bytes]:
    points = sorted({c % (len(data) + 1) for c in cuts})
    return [data[a:b] for a, b in zip([0, *points], [*points, len(data)], strict=True)]


@settings(PROPERTY, max_examples=examples(1500))
@given(
    data=st.one_of(_responses(), st.binary(max_size=200)),
    cuts=st.lists(st.integers(0, 4000), max_size=12),
    head=st.booleans(),
)
@example(
    data=b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\n5\r\nhello\r\n0\r\n\r\n",
    cuts=[17, 46, 49, 50, 58],
    head=False,
)
def test_a_response_reads_the_same_on_every_split(
    data: bytes, cuts: list[int], head: bool
) -> None:
    """Whole, cut anywhere, or byte by byte: one status, head, body and verdict."""
    whole = _outcome([data], head=head)
    assert _outcome(_cut(data, cuts), head=head) == whole
    if len(data) <= 300:
        assert _outcome([data[i : i + 1] for i in range(len(data))], head=head) == whole
    status, _version, headers, _body, failure, done, reusable = whole
    if failure is not None:
        assert not reusable
        assert not done
    if reusable:
        assert done
        assert failure is None
    if headers is not None:
        assert status >= 200
        assert status != 101
        for name, value in headers:
            assert name == name.lower()
            assert len(name) <= 253
            assert b"\r" not in value
            assert b"\n" not in value
            assert b"\x00" not in value


@settings(PROPERTY, max_examples=examples(400))
@given(
    declared=st.integers(0, 40),
    sent=st.integers(0, 40),
    chunked=st.booleans(),
    extra=st.binary(max_size=8),
)
def test_a_body_is_exactly_what_its_framing_says(
    declared: int, sent: int, chunked: bool, extra: bytes
) -> None:
    """Never a short body as a whole one, never bytes of a next message as body."""
    payload = bytes(range(65, 65 + 26)) * 2
    if chunked:
        wire = b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\n"
        wire += (
            b"%x\r\n%s\r\n0\r\n\r\n" % (sent, payload[:sent]) if sent else b"0\r\n\r\n"
        )
        declared = sent
    else:
        wire = b"HTTP/1.1 200 OK\r\ncontent-length: %d\r\n\r\n" % declared
        wire += payload[:sent]
    status, _v, _h, body, failure, done, reusable = _outcome([wire + extra], head=False)
    assert status == 200
    # After a length, every byte counts toward it; after the last chunk, none does.
    arrived = extra if chunked else payload[:sent] + extra
    wanted = 0 if chunked else declared
    if len(arrived) < wanted:
        assert failure is not None
        assert not done
        assert not reusable
        return
    assert done
    assert failure is None
    assert body == (payload[:sent] if chunked else arrived[:declared])
    stray = arrived[wanted:]
    assert reusable == (not stray)  # bytes nobody asked for spend the connection


# -- the request writer ----------------------------------------------------------

_NASTY = st.text(
    alphabet=st.sampled_from(
        [*list("abcXYZ019-_.~/:;=?&#%@ \t"), "\r", "\n", "\x00", "\x7f", "é", "€", "\\"]
    ),
    max_size=12,
)
_METHODS = st.one_of(
    st.sampled_from(["GET", "POST", "put", "DELETE", "QUERY", "HEAD", "PATCH"]), _NASTY
)
_HEADER_NAMES = st.one_of(
    st.sampled_from(
        [
            "x-a",
            "Authorization",
            "accept",
            "host",
            "content-length",
            "Transfer-Encoding",
            "connection",
            "cookie",
            "content-type",
            "user-agent",
            "te",
        ]
    ),
    _NASTY,
)
_REFUSED = (ValueError, TypeError, StarioError)


@PROPERTY
@given(
    method=_METHODS,
    path=_NASTY,
    headers=st.dictionaries(_HEADER_NAMES, _NASTY, max_size=4),
    params=st.dictionaries(_NASTY, _NASTY, max_size=2),
    cookies=st.dictionaries(_NASTY, _NASTY, max_size=2),
    body=st.one_of(st.none(), st.binary(max_size=20)),
    base=st.booleans(),
)
def test_a_request_is_refused_or_is_exactly_one_request(
    method: str,
    path: str,
    headers: dict[str, str],
    params: dict[str, str],
    cookies: dict[str, str],
    body: bytes | None,
    base: bool,
) -> None:
    """No caller's value can add a line, a header or a second request."""
    canned = Canned(answer(b"200 OK"))
    client = Client(transport=canned, base_url="http://api.test/v1" if base else "")
    url = path if base else f"http://api.test/{path}"

    async def run() -> None:
        await client.request(
            method, url, headers=headers, params=params, cookies=cookies, content=body
        )

    try:
        asyncio.run(run())
    except _REFUSED:
        assert canned.sent in ([], [b""])  # nothing reached the wire
        return
    (wire,) = canned.sent
    head, separator, sent_body = wire.partition(b"\r\n\r\n")
    assert separator
    lines = head.split(b"\r\n")
    for line in lines:
        assert b"\r" not in line
        assert b"\n" not in line
        assert b"\x00" not in line
    request_line = lines[0].split(b" ")
    assert len(request_line) == 3
    assert request_line[2] == b"HTTP/1.1"
    assert request_line[0] == method.upper().encode()
    target = request_line[1]
    assert target.startswith(b"/v1/" if base else b"/")
    assert all(0x21 <= byte <= 0x7E for byte in target)
    names = [line.partition(b": ")[0] for line in lines[1:]]
    assert all(b": " in line for line in lines[1:])
    assert lines[1] == b"host: api.test"
    assert names.count(b"host") == 1
    assert names.count(b"content-length") <= 1
    assert b"transfer-encoding" not in names
    allowed = {name.lower().encode("latin-1", "replace") for name in headers} | {
        b"host",
        b"user-agent",
        b"content-length",
        b"cookie",
    }
    assert set(names) <= allowed
    assert sent_body == (body or b"")
    if body:
        assert b"content-length: %d" % len(body) in lines


# -- URLs ------------------------------------------------------------------------

_URL_TEXT = st.text(
    alphabet=st.sampled_from(
        [
            *list("abhHtps019-_.~/:;=?&#%@[] \t\\"),
            "\r",
            "\n",
            "\x00",
            "é",
            "ß",
            "\u200b",
            "。",
            "\uff0f",
        ]
    ),
    max_size=24,
)


@settings(PROPERTY, max_examples=examples(1500))
@given(
    scheme=st.sampled_from(["http://", "https://", "HTTP://", "http:/", "ftp://", ""]),
    rest=_URL_TEXT,
)
@example(scheme="http://", rest="h:80\r\n/x")
@example(scheme="http://", rest="h/a?b#c")
@example(scheme="http://", rest="h\\@evil/")
def test_an_absolute_url_is_refused_or_safe_and_stable(scheme: str, rest: str) -> None:
    url = scheme + rest
    try:
        wire = absolute_url(url)
    except ValueError:
        with pytest.raises(ValueError):  # noqa: PT011
            urllib_absolute_url(url)  # the C reader never accepts more
        return
    assert wire == urllib_absolute_url(url)  # the C reader and urllib agree
    assert wire.isascii()
    assert all(0x21 <= ord(ch) <= 0x7E for ch in wire)
    assert "#" not in wire
    assert "\\" not in wire
    assert "@" not in urlsplit(wire).netloc
    assert absolute_url(wire) == wire  # encoding it twice changes nothing
    parts = urlsplit(wire)
    assert parts.scheme in ("http", "https")
    assert parts.hostname
    target, authority = wire_target(wire)
    assert authority == parts.netloc.encode()
    assert target.startswith(b"/")
    plain = split_plain(wire)
    if plain is not None:
        scheme_, host, port, authority_, target_ = plain
        assert (scheme_, host) == (parts.scheme, parts.hostname)
        assert port == (parts.port or {"http": 80, "https": 443}[parts.scheme])
        assert (authority_, target_) == (authority, target)


@settings(PROPERTY, max_examples=examples(1500))
@given(
    base=st.sampled_from(
        [
            "https://api.test",
            "https://api.test/",
            "https://api.test/v1",
            "http://h:81/a/b/",
        ]
    ),
    path=_URL_TEXT,
)
@example(base="https://api.test/v1", path="//evil.test/x")
@example(base="https://api.test/v1", path="/\\evil.test")
@example(base="https://api.test/v1", path="https://evil.test")
@example(base="https://api.test/v1", path="..%2f..%2fadmin")
@example(base="https://api.test/v1", path="%2e%2e/admin")
@example(base="https://api.test/v1", path="@evil.test/")
def test_a_path_never_leaves_its_base_url(base: str, path: str) -> None:
    """Whatever an app puts into a path, the request stays under base_url."""
    try:
        wire = build_url(base, path)
    except ValueError:
        return
    origin = urlsplit(base)
    parts = urlsplit(wire)
    assert (parts.scheme, parts.netloc) == (origin.scheme, origin.netloc)
    prefix = origin.path.rstrip("/") + "/"
    assert parts.path.startswith(prefix)
    for segment in parts.path.split("/"):
        assert segment.lower().replace("%2e", ".") not in (".", "..")
    _target, authority = wire_target(wire)
    assert authority == origin.netloc.encode()


# -- cookies ---------------------------------------------------------------------

_HOSTS = st.sampled_from(
    [
        "example.com",
        "api.example.com",
        "evil.com",
        "evilexample.com",
        "com",
        "example.co.uk",
        "other.co.uk",
        "localhost",
        "127.0.0.1",
        "7.0.0.1",
        "[::1]",
    ]
)
_COOKIE_TEXT = st.text(
    alphabet=st.sampled_from(
        [
            *list('abc019=;,. "\\/-_{}'),
            "\t",
            "é",
            "€",
            "\r",
            "\n",
            "\x00",
            "\x01",
            "\x7f",
        ]
    ),
    max_size=14,
)
_ATTRIBUTES = st.lists(
    st.one_of(
        st.sampled_from(
            [
                "Secure",
                "HttpOnly",
                "Path=/",
                "Path=/a",
                "Path=a",
                "Max-Age=0",
                "Max-Age=60",
                "Max-Age=-1",
                "Max-Age=99999999999999999999",
                "Expires=Wed, 09 Jun 2021 10:18:14 GMT",
                "Expires=garbage",
                "Domain=example.com",
                "Domain=.example.com",
                "Domain=com",
                "Domain=co.uk",
                "Domain=evil.com",
                "Domain=127.0.0.1",
                "Domain=0.0.1",
                "Domain=",
                "SameSite=None",
            ]
        ),
        _COOKIE_TEXT,
    ),
    max_size=4,
)
_NAMES = st.one_of(
    st.sampled_from(["sid", "__Host-sid", "__Secure-sid", "__host-x", "a"]),
    _COOKIE_TEXT,
)
_SET_COOKIES = st.builds(
    lambda name, value, attributes: "; ".join([f"{name}={value}", *attributes]),
    _NAMES,
    _COOKIE_TEXT,
    _ATTRIBUTES,
)


def _reaches(setter: str, domain: str, reader: str) -> bool:
    """Whether a cookie `setter` stored for `domain` may go to `reader` (RFC 6265)."""
    if reader == setter and domain == setter:
        return True
    numeric = any(h.replace(".", "").isdigit() or "[" in h for h in (setter, reader))
    return (
        not numeric
        and "." in domain
        and (setter == domain or setter.endswith("." + domain))
        and (reader == domain or reader.endswith("." + domain))
    )


@settings(PROPERTY, max_examples=examples(1500))
@given(
    stored=st.lists(
        st.tuples(_HOSTS, st.sampled_from(["/", "/a/b"]), st.booleans(), _SET_COOKIES),
        max_size=6,
    ),
    reader=_HOSTS,
    path=st.sampled_from(["/", "/a", "/a/b/c", "/ab"]),
    secure=st.booleans(),
)
def test_the_jar_sends_a_cookie_only_where_it_belongs(
    stored: list[tuple[str, str, bool, str]], reader: str, path: str, secure: bool
) -> None:
    jar = CookieJar()
    for host, request_path, over_tls, line in stored:
        jar.store(host, request_path, over_tls, [line])  # never raises
    sent = jar.cookies_for(reader, path, secure)
    for cookie in jar._cookies:
        setters = [host for host, _p, _s, line in stored if parse_set_cookie(line)]
        assert any(_reaches(host, cookie.domain, cookie.domain) for host in setters)
        if cookie.secure:
            assert any(over_tls for _h, _p, over_tls, _l in stored)
        lowered = cookie.name.lower()
        if lowered.startswith("__host-"):
            assert cookie.secure
            assert cookie.host_only
            assert cookie.path == "/"
        if lowered.startswith("__secure-"):
            assert cookie.secure
    numeric = reader.replace(".", "").isdigit() or "[" in reader
    now = time.time()

    def belongs(cookie: Any) -> bool:  # RFC 6265 section 5.4, written out again
        if cookie.host_only:
            on_host = reader == cookie.domain
        else:
            on_host = reader == cookie.domain or (
                reader.endswith("." + cookie.domain) and not numeric
            )
        under = cookie.path if cookie.path.endswith("/") else cookie.path + "/"
        on_path = path == cookie.path or path.startswith(under)
        fresh = cookie.expires is None or cookie.expires > now
        return on_host and on_path and fresh and (secure or not cookie.secure)

    expected = sorted((c.name, c.wire) for c in jar._cookies if belongs(c))
    assert sorted((name, value) for name, value in sent) == expected
    # The header is one valid field value, with one pair per cookie.
    header = serialize_cookie_header(dict(sent))
    assert all(ch == "\t" or 0x20 <= ord(ch) != 0x7F for ch in header)
    assert header.count(";") == max(0, len(dict(sent)) - 1)
    Headers().set("cookie", header) if header.isascii() else None


@settings(PROPERTY, max_examples=examples(1000))
@given(line=st.text(max_size=40))
def test_any_set_cookie_line_is_read_without_an_error(line: str) -> None:
    parsed = parse_set_cookie(line)
    jar = CookieJar()
    jar.store("example.com", "/", True, [line])
    if parsed is None:
        assert len(jar._cookies) == 0
        return
    name, value, attributes = parsed
    assert name
    assert ";" not in name
    assert "=" not in name
    assert ";" not in value
    assert all(key == key.lower() for key in attributes)
    assert len(jar._cookies) <= 1


# -- redirects -------------------------------------------------------------------

_LOCATIONS = st.builds(
    lambda prefix, host, tail: prefix + host + tail,
    st.sampled_from(
        [
            "http://",
            "https://",
            "HTTP://",
            "//",
            "/",
            "",
            "http:",
            "http:/",
            "\\\\",
            "/\\",
            "http://h@",
            "ftp://",
            "https:/\\",
        ]
    ),
    st.sampled_from(
        [
            "h",
            "H",
            "h:80",
            "h:443",
            "h:8080",
            "h.",
            "evil.test",
            "h.evil.test",
            "",
            "h%2eevil.test",
            "\uff48",
            "[::1]",
        ]
    ),
    st.sampled_from(["", "/", "/next", "/next?tok=T", "#frag", "/../x", "?a=1"]),
)


@settings(PROPERTY, max_examples=examples(600))
@given(
    location=_LOCATIONS,
    status=st.sampled_from([301, 302, 303, 307, 308]),
    method=st.sampled_from(["GET", "POST", "PUT", "HEAD"]),
    first=st.sampled_from(["http://h/start", "https://h/start"]),
)
def test_a_redirect_never_carries_credentials_to_another_origin(
    location: str, status: int, method: str, first: str
) -> None:
    canned = Canned(
        answer(b"%d Moved\r\nlocation: %s" % (status, location.encode("utf-8"))),
        answer(b"200 OK"),
    )
    client = Client(
        transport=canned,
        follow_redirects=True,
        headers={"x-api-key": "DEFAULT-KEY"},
        params={"tok": "DEFAULT-PARAM"},
    )

    async def run() -> Any:
        return await client.request(
            method,
            first,
            headers={
                "authorization": "CALL-AUTH",
                "cookie": "own=CALL-COOKIE",
                "proxy-authorization": "CALL-PROXY",
            },
            cookies={"session": "CALL-JAR"},
            content=b"BODY" if method in ("POST", "PUT") else None,
        )

    try:
        response = asyncio.run(run())
    except ClientError as exc:
        assert "Too many redirects" in str(exc)  # noqa: PT017  # a location that names itself
        return
    start = urlsplit(first)
    for wire, hop in zip(
        canned.sent[1:],
        [response, *response.history][::-1][1:] or [response],
        strict=False,
    ):
        head = wire.partition(b"\r\n\r\n")[0]
        host = next(
            line[6:].decode()
            for line in head.split(b"\r\n")
            if line.startswith(b"host: ")
        )
        target = urlsplit(hop.url)
        same = (target.scheme, (target.hostname or "").lower(), target.port or 0) in {
            (start.scheme, "h", 0),
            (start.scheme, "h", {"http": 80, "https": 443}[start.scheme]),
        }
        assert host.lower() == target.netloc.lower()
        assert not (start.scheme == "https" and target.scheme == "http")
        if not same:
            for secret in (
                b"DEFAULT-KEY",
                b"DEFAULT-PARAM",
                b"CALL-AUTH",
                b"CALL-COOKIE",
                b"CALL-PROXY",
                b"CALL-JAR",
            ):
                assert secret not in wire, (location, wire)


# -- HTTP/2 frames ---------------------------------------------------------------

_FRAMES = st.one_of(
    st.builds(
        h2.frame,
        st.integers(0, 11),
        st.integers(0, 255),
        st.sampled_from([0, 1, 1, 1, 2, 3, 5, 0x7FFFFFFF]),
        st.binary(max_size=40),
    ),
    st.builds(
        lambda code: h2.headers(1, h2.response_block(code)),
        st.sampled_from([200, 100, 404, 99]),
    ),
    st.builds(
        lambda body, end: h2.data(1, body, end=end),
        st.binary(max_size=64),
        st.booleans(),
    ),
    st.builds(lambda code: h2.rst(1, code), st.integers(0, 14)),
    st.builds(
        lambda last, code: h2.goaway(last, code),
        st.sampled_from([0, 1, 3]),
        st.integers(0, 14),
    ),
    st.builds(lambda n: h2.window_update(n, 0x7FFFFFFF), st.sampled_from([0, 1])),
    st.just(h2.settings((4, 0x7FFFFFFF))),
    st.just(h2.settings((3, 0))),
    st.just(h2.ping()),
    st.binary(max_size=30),
)


@settings(PROPERTY, max_examples=examples(500))
@given(frames=st.lists(_FRAMES, max_size=12), split=st.integers(1, 50))
def test_any_frames_leave_the_connection_in_a_defined_state(
    frames: list[bytes], split: int
) -> None:
    """Hostile frames never raise out of the protocol; each stream ends or stays open."""

    async def run() -> None:
        peer = Peer()
        peer.start()
        conn = peer.conn
        stream = conn.submit(b"GET", b"https", b"example.com", b"/", Headers())
        upload = (
            conn.submit(b"POST", b"https", b"example.com", b"/", Headers(), b"x" * 100)
            if conn.can_take
            else None
        )
        peer.feed(b"".join(frames), split=split)
        for one in (stream, upload):
            if one is None:
                continue
            while one.read() is not None:
                pass
            assert one.buffered == 0
            if one.closed and not one.done:
                assert one.failure
            if one.head_ready:
                assert one.status_code >= 200
            one.reset()
        assert conn.buffered == 0
        if conn.usable and not conn.can_take:
            # Still usable, yet no stream may open: only the server's limit.
            assert conn.remote_max_streams == 0 or conn.active
        conn.abort()
        await asyncio.sleep(0)

    asyncio.run(run())


# -- whole exchanges -------------------------------------------------------------


@settings(PROPERTY, max_examples=examples(150))
@given(
    body=st.binary(max_size=3000),
    limit=st.integers(0, 3200),
    cuts=st.lists(st.integers(0, 4000), max_size=6),
)
def test_max_response_bytes_is_exact_on_every_split(
    body: bytes, limit: int, cuts: list[int]
) -> None:
    pieces = [p for p in _cut(body, cuts) if p]
    wire = b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\n"
    wire += b"".join(b"%x\r\n%s\r\n" % (len(p), p) for p in pieces) + b"0\r\n\r\n"

    async def run() -> bytes:
        client = Client(transport=Canned(wire), max_response_bytes=limit)
        return (await client.get("http://h/")).content

    if len(body) > limit:
        with pytest.raises(ClientError, match="max_response_bytes"):
            asyncio.run(run())
    else:
        assert asyncio.run(run()) == body
