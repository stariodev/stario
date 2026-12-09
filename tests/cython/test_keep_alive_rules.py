"""When an HTTP/1 response keeps its connection, and what its head says.

Four rules from Go's net/http and RFC 9112 (5.10):

- An unread request body: drain at most 256 KiB after the handler; a head
  that sees more unsent says ``Connection: close`` (RFC 9112 9.6, 9.3).
- A draining app: every HTTP/1 head says ``Connection: close``.
- Chunked trailers share the head's ``max_header_bytes`` budget.
- HTTP/1.0 keep-alive: a response of known length says
  ``Connection: keep-alive`` (RFC 9112 C.2.2); a streamed one closes.
"""

from __future__ import annotations

import asyncio
import logging
import tracemalloc

import pytest

from stario import App, Route
from tests.cython import h2wire as h2
from tests.cython.http import RecordingTransport, make_protocol, response_statuses
from tests.helpers import assert_status_span

GIB = 1 << 30
KIB = 1024
LINGER = 2.0  # protocol.pyx LINGER_TIME


def _attach(app: App, **kwargs):
    proto = make_protocol(asyncio.get_running_loop(), app, **kwargs)
    transport = RecordingTransport(proto)
    proto.connection_made(transport)
    return proto, transport


async def _settle(app: App, *, wait: bool = True) -> None:
    for _ in range(3):
        await asyncio.sleep(0)
    if wait:
        await app.drain_tasks()


async def _finish(app: App, transport: RecordingTransport) -> None:
    for task in list(app.tasks):
        if not task.done():
            task.cancel()
    if not transport.is_closing():
        transport.close()
    await app.drain_tasks()


def _heads(transport: RecordingTransport) -> list[bytes]:
    """Each response head on the wire, lowercased."""
    raw = b"".join(transport.writes)
    return [
        part.split(b"\r\n\r\n", 1)[0].lower() for part in raw.split(b"HTTP/1.1 ")[1:]
    ]


def _connection_fields(head: bytes) -> list[bytes]:
    return [
        line.split(b":", 1)[1].strip()
        for line in head.split(b"\r\n")
        if line.startswith(b"connection:")
    ]


def _chunk(n: int) -> bytes:
    return b"%x\r\n" % n + b"y" * n + b"\r\n"


def _assert_lingering(proto, transport: RecordingTransport) -> None:
    """FIN is out, later input is dropped before the parser."""
    assert transport.eof
    assert not transport.is_closing()
    before = len(transport.writes)
    proto.data_received(b"y" * (1 << 20))
    proto.data_received(b"GET / HTTP/1.1\r\nHost: t\r\n\r\n")
    assert len(transport.writes) == before


# --- 1. An unread request body ------------------------------------------------


async def test_401_to_a_1_gib_upload_says_close_and_does_not_read_it() -> None:
    app = App()
    seen: list[int] = []

    async def deny(c, w) -> None:
        seen.append(1)
        w.text("no", status=401)

    app.add(Route("POST /upload"), deny)
    proto, transport = _attach(app)
    try:
        proto.data_received(
            b"POST /upload HTTP/1.1\r\nHost: t\r\nContent-Length: %d\r\n\r\n" % GIB
            + b"y" * (64 * KIB)
        )
        await _settle(app)
        assert response_statuses(transport.writes) == [401]
        (head,) = _heads(transport)
        assert _connection_fields(head) == [b"close"]
        _assert_lingering(proto, transport)
        # The linger is bounded in time: the socket closes after LINGER_TIME
        # (plus one sweep), whatever the client still sends.
        await asyncio.sleep(LINGER + 1.5)
        assert transport.is_closing()
        assert seen == [1]
    finally:
        await _finish(app, transport)


async def test_small_unread_body_keeps_the_connection() -> None:
    app = App()

    async def ignore(_c, w) -> None:
        w.text("ok")

    app.add(Route("POST /"), ignore)
    app.add(Route("GET /next"), ignore)
    proto, transport = _attach(app)
    try:
        proto.data_received(
            b"POST / HTTP/1.1\r\nHost: t\r\nContent-Length: %d\r\n\r\n" % (100 * KIB)
            + b"y" * (100 * KIB)
        )
        await _settle(app)
        proto.data_received(b"GET /next HTTP/1.1\r\nHost: t\r\n\r\n")
        await _settle(app)
        assert response_statuses(transport.writes) == [200, 200]
        assert all(_connection_fields(h) == [] for h in _heads(transport))
        assert not transport.eof
        assert not transport.is_closing()
    finally:
        await _finish(app, transport)


async def test_partly_read_body_with_256_kib_left_drains_and_keeps() -> None:
    """Exactly SMALL_BODY unsent at the head: drained, connection kept."""
    app = App()

    async def first_chunk(c, w) -> None:
        async for _ in c.req.stream(max_chunk=1):
            break
        w.text("ok")

    async def nxt(_c, w) -> None:
        w.text("next")

    app.add(Route("POST /"), first_chunk)
    app.add(Route("GET /next"), nxt)
    proto, transport = _attach(app)
    try:
        proto.data_received(
            b"POST / HTTP/1.1\r\nHost: t\r\nContent-Length: %d\r\n\r\n"
            % (256 * KIB + 10)
            + b"y" * 10
        )
        await _settle(app)
        assert response_statuses(transport.writes) == [200]
        assert _connection_fields(_heads(transport)[0]) == []
        proto.data_received(
            b"y" * (256 * KIB) + b"GET /next HTTP/1.1\r\nHost: t\r\n\r\n"
        )
        await _settle(app)
        assert response_statuses(transport.writes) == [200, 200]
        assert not transport.eof
        assert not transport.is_closing()
    finally:
        await _finish(app, transport)


async def test_partly_read_body_with_more_than_256_kib_left_says_close() -> None:
    app = App()

    async def first_chunk(c, w) -> None:
        async for _ in c.req.stream(max_chunk=1):
            break
        w.text("ok")

    app.add(Route("POST /"), first_chunk)
    proto, transport = _attach(app)
    try:
        proto.data_received(
            b"POST / HTTP/1.1\r\nHost: t\r\nContent-Length: %d\r\n\r\n"
            % (256 * KIB + 11)
            + b"y" * 10
        )
        await _settle(app)
        assert _connection_fields(_heads(transport)[0]) == [b"close"]
        _assert_lingering(proto, transport)
    finally:
        await _finish(app, transport)


async def test_unread_chunked_body_says_close() -> None:
    app = App()

    async def deny(_c, w) -> None:
        w.text("no", status=401)

    app.add(Route("POST /"), deny)
    proto, transport = _attach(app)
    try:
        proto.data_received(
            b"POST / HTTP/1.1\r\nHost: t\r\nTransfer-Encoding: chunked\r\n\r\n"
            + _chunk(10)
        )
        await _settle(app)
        assert response_statuses(transport.writes) == [401]
        assert _connection_fields(_heads(transport)[0]) == [b"close"]
        _assert_lingering(proto, transport)
    finally:
        await _finish(app, transport)


async def test_413_from_a_read_limit_on_a_chunked_body_says_close() -> None:
    """A failed read leaves an unknown rest: close, as Go's requestTooLarge."""
    app = App()

    async def small(c, _w) -> None:
        await c.req.body(max_size=10)

    app.add(Route("POST /"), small)
    proto, transport = _attach(app)
    try:
        proto.data_received(
            b"POST / HTTP/1.1\r\nHost: t\r\nTransfer-Encoding: chunked\r\n\r\n"
            + _chunk(100)
        )
        await _settle(app)
        assert response_statuses(transport.writes) == [413]
        assert _connection_fields(_heads(transport)[0]) == [b"close"]
        _assert_lingering(proto, transport)
    finally:
        await _finish(app, transport)


async def test_streamed_response_to_an_unread_upload_says_close() -> None:
    app = App()

    async def stream(_c, w) -> None:
        w.headers.set("content-type", "text/plain")
        w.write_headers(200)
        w.write(b"a")
        w.end()

    app.add(Route("POST /"), stream)
    proto, transport = _attach(app)
    try:
        proto.data_received(
            b"POST / HTTP/1.1\r\nHost: t\r\nContent-Length: %d\r\n\r\n" % GIB
        )
        await _settle(app)
        head = _heads(transport)[0]
        assert b"transfer-encoding: chunked" in head
        assert _connection_fields(head) == [b"close"]
        _assert_lingering(proto, transport)
    finally:
        await _finish(app, transport)


async def test_unread_upload_behind_a_pipelined_request_closes_after_it() -> None:
    """The earlier response keeps its framing; only the upload's head closes."""
    app = App()
    release = asyncio.Event()

    async def slow(_c, w) -> None:
        await release.wait()
        w.text("slow")

    async def deny(_c, w) -> None:
        w.text("no", status=401)

    app.add(Route("GET /slow"), slow)
    app.add(Route("POST /upload"), deny)
    proto, transport = _attach(app)
    try:
        proto.data_received(
            b"GET /slow HTTP/1.1\r\nHost: t\r\n\r\n"
            b"POST /upload HTTP/1.1\r\nHost: t\r\nContent-Length: %d\r\n\r\n" % GIB
        )
        await _settle(app, wait=False)
        assert transport.writes == []
        release.set()
        await _settle(app)
        assert response_statuses(transport.writes) == [200, 401]
        first, second = _heads(transport)
        assert _connection_fields(first) == []
        assert _connection_fields(second) == [b"close"]
        _assert_lingering(proto, transport)
    finally:
        release.set()
        await _finish(app, transport)


async def test_pipelined_requests_behind_a_drained_body_are_answered() -> None:
    app = App()

    async def first_chunk(c, w) -> None:
        async for _ in c.req.stream(max_chunk=1):
            break
        w.text("ok")

    async def nxt(c, w) -> None:
        w.text(c.req.path)

    app.add(Route("POST /"), first_chunk)
    app.add(Route("GET /a"), nxt)
    app.add(Route("GET /b"), nxt)
    proto, transport = _attach(app)
    try:
        proto.data_received(
            b"POST / HTTP/1.1\r\nHost: t\r\nTransfer-Encoding: chunked\r\n\r\n"
            + _chunk(10)
            + _chunk(200 * KIB)
            + b"0\r\n\r\n"
            b"GET /a HTTP/1.1\r\nHost: t\r\n\r\n"
            b"GET /b HTTP/1.1\r\nHost: t\r\n\r\n"
        )
        await _settle(app)
        assert response_statuses(transport.writes) == [200, 200, 200]
        assert all(_connection_fields(h) == [] for h in _heads(transport))
        assert b"".join(transport.writes).endswith(b"/b")
        assert not transport.is_closing()
    finally:
        await _finish(app, transport)


async def test_unread_expect_continue_body_still_closes_without_100() -> None:
    app = App()

    async def deny(_c, w) -> None:
        w.text("no", status=401)

    app.add(Route("POST /"), deny)
    proto, transport = _attach(app)
    try:
        proto.data_received(
            b"POST / HTTP/1.1\r\nHost: t\r\nContent-Length: 10\r\n"
            b"Expect: 100-continue\r\n\r\n"
        )
        await _settle(app)
        assert response_statuses(transport.writes) == [401]
        assert b"100 continue" not in b"".join(transport.writes).lower()
        assert _connection_fields(_heads(transport)[0]) == [b"close"]
    finally:
        await _finish(app, transport)


# --- 1b. A body read after the response (5.9 behaviour) ---------------------


def _late_reader(got: dict[str, object]):
    async def accept_then_read(c, w) -> None:
        w.text("accepted", status=202)
        try:
            got["len"] = len(await c.req.body())
        except BaseException as exc:
            got["err"] = repr(exc)

    return accept_then_read


@pytest.mark.parametrize("n", [300 * KIB, 1 << 20])
async def test_h1_body_read_after_the_response_is_whole(n: int) -> None:
    """The head says close, but reads work until the handler returns (Go)."""
    app = App()
    got: dict[str, object] = {}
    app.add(Route("POST /"), _late_reader(got))
    proto, transport = _attach(app)
    try:
        proto.data_received(
            b"POST / HTTP/1.1\r\nHost: t\r\nContent-Length: %d\r\n\r\n" % n
        )
        await _settle(app, wait=False)
        assert response_statuses(transport.writes) == [202]
        assert _connection_fields(_heads(transport)[0]) == [b"close"]
        for _ in range(16):
            proto.data_received(b"y" * (n // 16))
            await asyncio.sleep(0)
        # A request after the body is not read: the head said close.
        proto.data_received(b"GET / HTTP/1.1\r\nHost: t\r\n\r\n")
        await _settle(app)
        assert got == {"len": n}
        assert response_statuses(transport.writes) == [202]
        assert transport.is_closing()
    finally:
        await _finish(app, transport)


async def test_h1_chunked_body_after_the_response_is_whole() -> None:
    app = App()
    got: dict[str, object] = {}
    app.add(Route("POST /"), _late_reader(got))
    proto, transport = _attach(app)
    try:
        proto.data_received(
            b"POST / HTTP/1.1\r\nHost: t\r\nTransfer-Encoding: chunked\r\n\r\n"
        )
        await _settle(app, wait=False)
        assert _connection_fields(_heads(transport)[0]) == [b"close"]
        proto.data_received(b"5\r\nhello\r\n0\r\n\r\n")
        await _settle(app)
        assert got == {"len": 5}
        assert transport.is_closing()
    finally:
        await _finish(app, transport)


@pytest.mark.parametrize("n", [300 * KIB, 1 << 20])
async def test_h2_body_read_after_the_response_is_whole(n: int) -> None:
    app = App()
    got: dict[str, object] = {}
    app.add(Route("POST /"), _late_reader(got))
    proto, transport = _attach(app)
    try:
        proto.data_received(h2.H2_PREFACE + h2.pack_frame(h2.TYPE_SETTINGS, 0, 0))
        proto.data_received(h2.pack_frame(h2.TYPE_SETTINGS, h2.FLAG_ACK, 0))
        proto.data_received(
            h2.pack_frame(
                h2.TYPE_HEADERS,
                h2.FLAG_END_HEADERS,
                1,
                h2.encode_request(
                    method="POST",
                    extra=[(b"content-length", str(n).encode())],
                ),
            )
        )
        await _settle(app, wait=False)
        frame = 16 * KIB
        for off in range(0, n, frame):
            end = h2.FLAG_END_STREAM if off + frame >= n else 0
            size = min(frame, n - off)
            proto.data_received(h2.pack_frame(h2.TYPE_DATA, end, 1, b"y" * size))
            await asyncio.sleep(0)
        async with asyncio.timeout(5):
            await _settle(app)
        assert got == {"len": n}
        assert not transport.is_closing()
    finally:
        await _finish(app, transport)


async def test_unread_body_after_the_response_stays_paused_then_closes() -> None:
    """Responded, never read, still running: the socket is paused, so the
    server holds about 64 KiB; when the handler returns, a lingering close."""
    app = App()
    release = asyncio.Event()
    seen: dict[str, object] = {}

    async def respond_then_wait(c, w) -> None:
        w.text("no", status=401)
        await release.wait()
        seen["used"] = c._exchange_id

    app.add(Route("POST /"), respond_then_wait)
    proto, transport = _attach(app)
    try:
        proto.data_received(
            b"POST / HTTP/1.1\r\nHost: t\r\nContent-Length: %d\r\n\r\n" % GIB
        )
        await _settle(app, wait=False)
        for _ in range(16):
            proto.data_received(b"y" * (64 * KIB))
            await asyncio.sleep(0)
        assert transport.reading_calls[-1] == "pause"
        assert not transport.eof
        release.set()
        await _settle(app)
        _assert_lingering(proto, transport)
    finally:
        release.set()
        await _finish(app, transport)


async def test_malformed_body_while_reading_is_marked_server_closed() -> None:
    """A protocol error closes the connection: the handler's
    ClientDisconnected is the server's close, not a client that left."""
    from stario.testing.tracer import TestTracer

    app = App()
    seen: dict[str, object] = {}

    async def read(c, w) -> None:
        try:
            await c.req.body()
        finally:
            seen["server_closed"] = w.server_closed

    app.add(Route("POST /"), read)
    with TestTracer() as tracer:
        proto, transport = _attach(app, tracer=tracer)
        try:
            proto.data_received(
                b"POST / HTTP/1.1\r\nHost: t\r\nTransfer-Encoding: chunked\r\n\r\n"
                b"3\r\nabc\r\nzz\r\n"
            )
            await _settle(app)
            assert seen == {"server_closed": True}
            assert response_statuses(transport.writes) == [400]
            # The protocol error already ended the span with its 400.
            assert_status_span(tracer, 400)
            spans = tracer.finished_spans()
            assert not any(sp.attributes.get("request.client_left") for sp in spans)
        finally:
            await _finish(app, transport)


# --- 2. A draining app --------------------------------------------------------


@pytest.mark.parametrize("streamed", [False, True])
async def test_response_while_shutting_down_says_close(streamed: bool) -> None:
    app = App()

    async def page(_c, w) -> None:
        if streamed:
            w.headers.set("content-type", "text/plain")
            w.write_headers(200)
            w.write(b"bye")
            w.end()
        else:
            w.text("bye")

    app.add(Route("GET /"), page)
    proto, transport = _attach(app)
    try:
        proto.data_received(b"GET / HTTP/1.1\r\nHost: t\r\n\r\n")
        await _settle(app)
        assert _connection_fields(_heads(transport)[0]) == []
        assert not transport.is_closing()

        app.signal_shutdown()
        proto.data_received(
            b"GET / HTTP/1.1\r\nHost: t\r\n\r\nGET / HTTP/1.1\r\nHost: t\r\n\r\n"
        )
        await _settle(app)
        assert response_statuses(transport.writes) == [200, 200]
        assert _connection_fields(_heads(transport)[1]) == [b"close"]
        assert transport.is_closing()
    finally:
        await _finish(app, transport)


async def test_shutdown_close_replaces_a_handler_keep_alive_field() -> None:
    app = App()

    async def page(_c, w) -> None:
        w.headers.set("connection", "keep-alive")
        w.text("bye")

    app.add(Route("GET /"), page)
    proto, transport = _attach(app)
    try:
        app.signal_shutdown()
        proto.data_received(b"GET / HTTP/1.1\r\nHost: t\r\n\r\n")
        await _settle(app)
        assert _connection_fields(_heads(transport)[0]) == [b"close"]
        assert transport.is_closing()
    finally:
        await _finish(app, transport)


# --- 3. Trailers count against max_header_bytes ------------------------------


async def _upload_app() -> App:
    app = App()

    async def upload(c, w) -> None:
        w.text((await c.req.body()).decode())

    async def nxt(_c, w) -> None:
        w.text("next")

    app.add(Route("POST /"), upload)
    app.add(Route("GET /next"), nxt)
    return app


async def test_trailers_under_the_budget_are_dropped_and_keep_the_connection() -> None:
    app = await _upload_app()
    proto, transport = _attach(app, max_header_bytes=1024)
    try:
        proto.data_received(
            b"POST / HTTP/1.1\r\nHost: t\r\nTransfer-Encoding: chunked\r\n\r\n"
            b"3\r\nabc\r\n0\r\nX-T: " + b"a" * 600 + b"\r\n\r\n"
            b"GET /next HTTP/1.1\r\nHost: t\r\n\r\n"
        )
        await _settle(app)
        assert response_statuses(transport.writes) == [200, 200]
        assert b"\r\n\r\nabc" in b"".join(transport.writes)
        assert not transport.is_closing()
    finally:
        await _finish(app, transport)


async def test_trailers_share_the_head_budget() -> None:
    """Head and trailers together, not each alone, must fit."""
    app = await _upload_app()
    proto, transport = _attach(app, max_header_bytes=1024)
    try:
        proto.data_received(
            b"POST / HTTP/1.1\r\nHost: t\r\nTransfer-Encoding: chunked\r\n"
            b"X-H: " + b"h" * 500 + b"\r\n\r\n"
            b"3\r\nabc\r\n0\r\nX-T: " + b"a" * 500 + b"\r\n\r\n"
        )
        await _settle(app)
        assert response_statuses(transport.writes) == [431]
        assert _connection_fields(_heads(transport)[0]) == [b"close"]
        assert transport.is_closing()
    finally:
        await _finish(app, transport)


async def test_many_small_trailers_over_the_budget_give_431() -> None:
    app = await _upload_app()
    proto, transport = _attach(app, max_header_bytes=1024)
    try:
        proto.data_received(
            b"POST / HTTP/1.1\r\nHost: t\r\nTransfer-Encoding: chunked\r\n\r\n"
            b"3\r\nabc\r\n0\r\n" + b"a:\r\n" * 100 + b"\r\n"
        )
        await _settle(app)
        assert response_statuses(transport.writes) == [431]
        assert transport.is_closing()
    finally:
        await _finish(app, transport)


async def test_trailers_over_the_budget_after_the_response_only_close() -> None:
    """A response already out gets no second status; the connection closes."""
    app = App()

    async def early(c, w) -> None:
        async for _ in c.req.stream(max_chunk=1):
            break
        w.text("early")

    app.add(Route("POST /"), early)
    proto, transport = _attach(app, max_header_bytes=1024)
    try:
        proto.data_received(
            b"POST / HTTP/1.1\r\nHost: t\r\nTransfer-Encoding: chunked\r\n\r\n"
            b"3\r\nabc\r\n"
        )
        await _settle(app)
        assert response_statuses(transport.writes) == [200]
        proto.data_received(b"0\r\nX-T: " + b"a" * 2048 + b"\r\n\r\n")
        await _settle(app)
        assert response_statuses(transport.writes) == [200]
        assert transport.is_closing()
    finally:
        await _finish(app, transport)


def _flood() -> bytes:
    line = b"X-Flood: " + b"f" * 40 + b"\r\n"
    return (
        b"POST / HTTP/1.1\r\nHost: t\r\nTransfer-Encoding: chunked\r\n\r\n"
        b"3\r\nabc\r\n0\r\n" + line * 40_000 + b"\r\n"
    )


@pytest.mark.parametrize("split", ["whole", "parts", "bytes"])
async def test_trailer_flood_is_bounded_and_split_independent(split: str) -> None:
    """2 MB of trailers against an 8 KiB budget: one 431, then close.

    The outcome is the same however the bytes arrive, and the server holds
    no more than a small, fixed amount for them."""
    data = _flood()
    if split == "whole":
        pieces = [data]
    elif split == "parts":
        pieces = [data[i : i + 1000] for i in range(0, len(data), 1000)]
    else:
        # One byte at a time through the head and the first trailers; the
        # connection is rejected long before the end.
        pieces = [data[i : i + 1] for i in range(0, 20_000)] + [data[20_000:]]
    app = await _upload_app()
    proto, transport = _attach(app, max_header_bytes=8 * KIB)
    try:
        tracemalloc.start()
        try:
            for piece in pieces:
                proto.data_received(piece)
            await _settle(app)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert response_statuses(transport.writes) == [431]
        assert _connection_fields(_heads(transport)[0]) == [b"close"]
        assert transport.is_closing()
        assert peak < 256 * KIB, peak
    finally:
        await _finish(app, transport)


HEAD_WIRE_ALLOWANCE = 16 * KIB  # protocol.pyx
OWS_LINE = b"a:" + b" " * 15000 + b"x\r\n"


def _feed_until_closed(proto, transport, pieces) -> int:
    fed = 0
    for piece in pieces:
        if transport.is_closing() or transport.eof:
            break
        proto.data_received(piece)
        fed += len(piece)
    return fed


@pytest.mark.parametrize("split", ["whole", "lines", "parts"])
@pytest.mark.parametrize("where", ["head", "trailers"])
async def test_whitespace_before_values_counts_against_the_budget(
    split: str, where: str
) -> None:
    """Fields of ``a:``, 15 KB of spaces and ``x``: the spans are 2 bytes
    each, the wire 15 KB. The budget counts the wire: 431 and close once
    the head (or the trailers) pass ``max_header_bytes`` by 16 KiB."""
    app = await _upload_app()

    async def page(_c, w) -> None:
        w.text("ran")

    app.add(Route("GET /"), page)
    proto, transport = _attach(app)
    if where == "head":
        start = b"GET / HTTP/1.1\r\nHost: t\r\n"
    else:
        start = (
            b"POST / HTTP/1.1\r\nHost: t\r\nTransfer-Encoding: chunked\r\n\r\n"
            b"3\r\nabc\r\n0\r\n"
        )
    flood = OWS_LINE * 100 + b"\r\n"
    if split == "whole":
        pieces = [start + flood]
    elif split == "lines":
        pieces = [start] + [OWS_LINE] * 100 + [b"\r\n"]
    else:
        pieces = [start] + [flood[i : i + 1000] for i in range(0, len(flood), 1000)]
    try:
        fed = _feed_until_closed(proto, transport, pieces)
        await _settle(app)
        assert response_statuses(transport.writes) == [431]
        assert transport.is_closing()
        if split != "whole":
            assert fed <= 64 * KIB + HEAD_WIRE_ALLOWANCE + len(start) + len(OWS_LINE)
    finally:
        await _finish(app, transport)


@pytest.mark.parametrize("where", ["head", "trailers"])
async def test_one_endless_line_of_whitespace_is_bounded(where: str) -> None:
    """``a:`` and spaces with no value and no line end: no span callback
    comes, so the check after each read ends it."""
    app = await _upload_app()
    proto, transport = _attach(app)
    if where == "head":
        start = b"GET / HTTP/1.1\r\nHost: t\r\na:"
    else:
        start = (
            b"POST / HTTP/1.1\r\nHost: t\r\nTransfer-Encoding: chunked\r\n\r\n"
            b"3\r\nabc\r\n0\r\na:"
        )
    try:
        fed = _feed_until_closed(proto, transport, [start] + [b" " * 1000] * 1000)
        await _settle(app)
        assert transport.is_closing()
        assert fed <= 64 * KIB + HEAD_WIRE_ALLOWANCE + 2000
    finally:
        await _finish(app, transport)


async def test_a_head_with_ordinary_whitespace_still_passes() -> None:
    """Padding inside the budget is fine: 40 fields with 200 spaces each,
    and a head whose spans fill most of the budget."""
    app = App()

    async def page(_c, w) -> None:
        w.text("ok")

    app.add(Route("GET /"), page)
    proto, transport = _attach(app, max_header_bytes=16 * KIB)
    try:
        padded = b"".join(b"x-%d:" % i + b" " * 200 + b"v\r\n" for i in range(40))
        proto.data_received(b"GET / HTTP/1.1\r\nHost: t\r\n" + padded + b"\r\n")
        full = b"".join(b"x-%d: " % i + b"v" * 200 + b"\r\n" for i in range(60))
        proto.data_received(b"GET / HTTP/1.1\r\nHost: t\r\n" + full + b"\r\n")
        await _settle(app)
        assert response_statuses(transport.writes) == [200, 200]
        assert not transport.is_closing()
    finally:
        await _finish(app, transport)


# --- 4. HTTP/1.0 keep-alive ---------------------------------------------------


def _h10_app() -> App:
    app = App()

    async def page(c, w) -> None:
        w.text(c.req.path)

    async def stream(_c, w) -> None:
        w.headers.set("content-type", "text/plain")
        w.write_headers(200)
        w.write(b"streamed")
        w.end()

    async def empty(_c, w) -> None:
        w.empty(204)

    async def own_close(_c, w) -> None:
        w.headers.set("connection", "close")
        w.text("bye")

    async def known_stream(_c, w) -> None:
        w.headers.set("content-type", "text/plain")
        w.headers.set("content-length", "5")
        w.write_headers(200)
        w.write(b"known")
        w.end()

    app.add(Route("GET /a"), page)
    app.add(Route("GET /b"), page)
    app.add(Route("HEAD /a"), page)
    app.add(Route("GET /stream"), stream)
    app.add(Route("HEAD /stream"), stream)
    app.add(Route("GET /empty"), empty)
    app.add(Route("GET /close"), own_close)
    app.add(Route("GET /known"), known_stream)
    return app


@pytest.mark.parametrize("path", ["/a", "/empty", "/known", "HEAD /a", "HEAD /stream"])
async def test_http10_keep_alive_is_confirmed_and_reused(path: str) -> None:
    app = _h10_app()
    proto, transport = _attach(app)
    method, _, target = path.rpartition(" ")
    method = method or "GET"
    try:
        proto.data_received(
            b"%s %s HTTP/1.0\r\nConnection: keep-alive\r\n\r\n"
            % (method.encode(), target.encode())
        )
        await _settle(app)
        assert _connection_fields(_heads(transport)[0]) == [b"keep-alive"]
        assert not transport.is_closing()
        proto.data_received(b"GET /b HTTP/1.0\r\nConnection: Keep-Alive\r\n\r\n")
        await _settle(app)
        assert len(_heads(transport)) == 2
        assert _connection_fields(_heads(transport)[1]) == [b"keep-alive"]
        assert b"".join(transport.writes).endswith(b"/b")
        assert not transport.is_closing()
    finally:
        await _finish(app, transport)


async def test_http10_streamed_response_closes() -> None:
    app = _h10_app()
    proto, transport = _attach(app)
    try:
        proto.data_received(b"GET /stream HTTP/1.0\r\nConnection: keep-alive\r\n\r\n")
        await _settle(app)
        head = _heads(transport)[0]
        assert _connection_fields(head) == [b"close"]
        assert b"transfer-encoding" not in head
        assert b"".join(transport.writes).endswith(b"streamed")
        assert transport.is_closing()
    finally:
        await _finish(app, transport)


@pytest.mark.parametrize("path", [b"/a", b"/stream"])
async def test_http10_without_keep_alive_closes(path: bytes) -> None:
    app = _h10_app()
    proto, transport = _attach(app)
    try:
        proto.data_received(b"GET %s HTTP/1.0\r\n\r\n" % path)
        await _settle(app)
        head = _heads(transport)[0]
        assert b"keep-alive" not in head
        assert transport.is_closing()
    finally:
        await _finish(app, transport)


async def test_http10_handler_close_field_is_kept_once() -> None:
    app = _h10_app()
    proto, transport = _attach(app)
    try:
        proto.data_received(b"GET /close HTTP/1.0\r\nConnection: keep-alive\r\n\r\n")
        await _settle(app)
        assert _connection_fields(_heads(transport)[0]) == [b"close"]
        assert transport.is_closing()
    finally:
        await _finish(app, transport)


async def test_http10_keep_alive_while_shutting_down_says_close() -> None:
    app = _h10_app()
    proto, transport = _attach(app)
    try:
        app.signal_shutdown()
        proto.data_received(b"GET /a HTTP/1.0\r\nConnection: keep-alive\r\n\r\n")
        await _settle(app)
        assert _connection_fields(_heads(transport)[0]) == [b"close"]
        assert transport.is_closing()
    finally:
        await _finish(app, transport)


async def test_http11_response_has_no_connection_field() -> None:
    """The common case writes nothing new: no keep-alive on HTTP/1.1."""
    app = _h10_app()
    proto, transport = _attach(app)
    try:
        proto.data_received(b"GET /a HTTP/1.1\r\nHost: t\r\n\r\n")
        await _settle(app)
        assert _connection_fields(_heads(transport)[0]) == []
        assert not transport.is_closing()
    finally:
        await _finish(app, transport)


async def test_server_close_during_a_read_is_logged_not_called_a_client_leaving(
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = App()

    async def read(c, _w) -> None:
        await c.req.body()

    app.add(Route("POST /"), read)
    proto, transport = _attach(app)
    try:
        with caplog.at_level(logging.INFO, logger="stario.http"):
            proto.data_received(
                b"POST / HTTP/1.1\r\nHost: t\r\nTransfer-Encoding: chunked\r\n\r\n"
                b"3\r\nabc\r\nzz\r\n"
            )
            await _settle(app)
        assert "Connection closed by the server" in caplog.text
    finally:
        await _finish(app, transport)


@pytest.mark.parametrize("traced", [False, True], ids=["log", "span"])
async def test_a_quiet_return_after_a_server_close_is_not_an_error(
    caplog: pytest.LogCaptureFixture, traced: bool
) -> None:
    """The handler catches the ClientDisconnected of a malformed body and
    returns: the server's 400 was the answer, so no error log and no failed
    span."""
    from stario.testing.tracer import TestTracer

    app = App()

    async def read(c, w) -> None:
        try:
            await c.req.body()
        except Exception:
            return
        w.text("ok")

    app.add(Route("POST /"), read)
    with TestTracer() as tracer:
        proto, transport = _attach(app, **({"tracer": tracer} if traced else {}))
        try:
            with caplog.at_level(logging.INFO, logger="stario.http"):
                proto.data_received(
                    b"POST / HTTP/1.1\r\nHost: t\r\nTransfer-Encoding: chunked\r\n\r\n"
                    b"3\r\nabcX"
                )
                await _settle(app)
            assert response_statuses(transport.writes) == [400]
            assert transport.is_closing()
            assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
            assert "without sending a response" not in caplog.text
            if traced:
                # The protocol error ended the span with its 400; the return
                # adds no failure to it.
                assert_status_span(tracer, 400)
                assert not any(sp.status == "error" for sp in tracer.finished_spans())
        finally:
            await _finish(app, transport)


async def test_a_deferred_protocol_error_does_not_mark_the_earlier_request() -> None:
    """A malformed request behind a pipelined one: the earlier response goes
    out normally, so its handler does not see ``w.server_closed``."""
    app = App()
    release = asyncio.Event()
    seen: dict[str, object] = {}

    async def slow(c, w) -> None:
        await release.wait()
        seen["server_closed"] = w.server_closed
        w.text("slow")

    async def read(c, w) -> None:
        await c.req.body()
        w.text("read")

    app.add(Route("GET /slow"), slow)
    app.add(Route("POST /"), read)
    proto, transport = _attach(app)
    try:
        proto.data_received(
            b"GET /slow HTTP/1.1\r\nHost: t\r\n\r\n"
            b"POST / HTTP/1.1\r\nHost: t\r\nTransfer-Encoding: chunked\r\n\r\n"
            b"3\r\nabcX"
        )
        await _settle(app, wait=False)
        assert not transport.is_closing()
        release.set()
        await _settle(app)
        assert seen == {"server_closed": False}
        assert response_statuses(transport.writes) == [200, 400]
        assert transport.is_closing()
    finally:
        release.set()
        await _finish(app, transport)


# --- Chunk extensions (CVE-2024-22019 class) ----------------------------------

MAX_CHUNK_EXTENSIONS = 16 * KIB  # protocol.pyx


def _ext_app(got: dict[str, object]) -> App:
    app = App()

    async def read(c, w) -> None:
        try:
            got["body"] = await c.req.body()
        except BaseException as exc:
            got["err"] = type(exc).__name__
            raise
        w.text("ok")

    app.add(Route("POST /"), read)
    return app


@pytest.mark.parametrize("split", ["whole", "parts", "bytes"])
async def test_a_chunk_extension_flood_ends_early_with_400(split: str) -> None:
    """`1;` and then extension bytes without end: 400 and close after at most
    MAX_CHUNK_EXTENSIONS of them, however the bytes arrive."""
    got: dict[str, object] = {}
    app = _ext_app(got)
    proto, transport = _attach(app)
    head = b"POST / HTTP/1.1\r\nHost: t\r\nTransfer-Encoding: chunked\r\n\r\n1;"
    fed = 0
    try:
        proto.data_received(head)
        await _settle(app, wait=False)
        piece = (
            b"a"
            if split == "bytes"
            else b"a" * (64 * KIB if split == "whole" else 1000)
        )
        limit = 1 << 30 if split != "bytes" else 64 * KIB
        while fed < limit and not transport.is_closing():
            proto.data_received(piece)
            fed += len(piece)
        await _settle(app)
        assert response_statuses(transport.writes) == [400]
        assert transport.is_closing()
        assert fed <= MAX_CHUNK_EXTENSIONS + len(piece)
        assert got.get("err") == "ClientDisconnected"
    finally:
        await _finish(app, transport)


async def test_chunk_extensions_under_the_limit_are_ignored() -> None:
    got: dict[str, object] = {}
    app = _ext_app(got)
    proto, transport = _attach(app)
    near = b"x" * (MAX_CHUNK_EXTENSIONS - 100)
    try:
        proto.data_received(
            b"POST / HTTP/1.1\r\nHost: t\r\nTransfer-Encoding: chunked\r\n\r\n"
            b'3;name=value;quoted="a b";flag\r\nabc\r\n'
            # Each line has its own budget: two lines near it both pass.
            # Their chunks carry enough data to pay for the framing (Go's
            # excess rule: 16 bytes plus twice the data per chunk).
            b"2008;e=" + near + b"\r\n" + b"d" * 0x2008 + b"\r\n"
            b"2008;e=" + near + b"\r\n" + b"f" * 0x2008 + b"\r\n"
            b"0\r\n\r\n"
        )
        await _settle(app)
        assert got == {"body": b"abc" + b"d" * 0x2008 + b"f" * 0x2008}
        assert response_statuses(transport.writes) == [200]
        assert not transport.is_closing()
    finally:
        await _finish(app, transport)


# --- The drain deadline --------------------------------------------------------


def _drain_app() -> App:
    app = App()

    async def first(c, w) -> None:
        async for _ in c.req.stream(max_chunk=1):
            break
        w.text("ok")

    app.add(Route("POST /"), first)
    return app


async def _drain_until_closed(proto, transport, piece: bytes, seconds: int) -> float:
    loop = asyncio.get_running_loop()
    start = loop.time()
    for _ in range(seconds):
        if transport.is_closing() or transport.eof:
            break
        proto.data_received(piece)
        await asyncio.sleep(1)
    return loop.time() - start


@pytest.mark.parametrize("piece", [b"1\r\nx\r\n", b"0"], ids=["trickle", "zeros"])
@pytest.mark.parametrize(
    ("keep_alive", "bound"), [(5.0, 5.0), (0.0, 8.0)], ids=["idle", "body"]
)
async def test_a_drain_after_the_handler_has_one_deadline(
    piece: bytes, keep_alive: float, bound: float
) -> None:
    """A client that trickles the body (or leading zeros) after the handler
    returned: closed at keep_alive_timeout (body_timeout when that is off),
    however often it sends."""
    app = _drain_app()
    proto, transport = _attach(app, keep_alive_timeout=keep_alive, body_timeout=8.0)
    try:
        proto.data_received(
            b"POST / HTTP/1.1\r\nHost: t\r\nTransfer-Encoding: chunked\r\n\r\n"
            + _chunk(1)
        )
        await _settle(app)
        assert response_statuses(transport.writes) == [200]
        took = await _drain_until_closed(proto, transport, piece, 100)
        assert transport.is_closing()
        assert bound <= took <= bound + 2.5
    finally:
        await _finish(app, transport)


@pytest.mark.parametrize("trickle", [True, False], ids=["trickle", "silent"])
async def test_a_drain_that_starts_silent_still_has_its_deadline(trickle: bool) -> None:
    """The handler answers, runs on while the client sends a few body bytes
    (they clear the idle deadline of the response), then returns. The
    client sends nothing more: the drain deadline closes it all the same."""
    app = App()

    async def answer_then_wait(c, w) -> None:
        async for _ in c.req.stream(max_chunk=1):
            break
        w.text("ok")
        await asyncio.sleep(0.5)

    app.add(Route("POST /"), answer_then_wait)
    proto, transport = _attach(app, keep_alive_timeout=1.0, body_timeout=1.0)
    loop = asyncio.get_running_loop()
    try:
        proto.data_received(
            b"POST / HTTP/1.1\r\nHost: t\r\nTransfer-Encoding: chunked\r\n\r\n"
            + _chunk(1)
        )
        await _settle(app, wait=False)
        assert response_statuses(transport.writes) == [200]
        if trickle:
            proto.data_received(b"100\r\n")
            for _ in range(3):
                await asyncio.sleep(0.1)
                proto.data_received(b"z")
        await app.drain_tasks()
        start = loop.time()
        while not transport.is_closing() and loop.time() - start < 30:
            await asyncio.sleep(0.25)
        assert transport.is_closing()
        assert loop.time() - start <= 1.0 + 1.5
    finally:
        await _finish(app, transport)


async def test_a_drain_with_timeouts_off_waits_as_other_timeouts_do() -> None:
    """``timeout_cleanup="off"`` (the test client): no deadline, as for the
    header and idle timeouts there."""
    from stario.http.compression import CompressionConfig
    from stario.telemetry.noop import NoOpTracer
    from stario_cython.protocol import HttpProtocol
    from tests.cython.http import connection_set

    app = _drain_app()
    proto = HttpProtocol(
        asyncio.get_running_loop(),
        app,
        NoOpTracer(),
        CompressionConfig(),
        connection_set(),
        timeout_cleanup="off",
    )
    transport = RecordingTransport(proto)
    proto.connection_made(transport)
    try:
        proto.data_received(
            b"POST / HTTP/1.1\r\nHost: t\r\nTransfer-Encoding: chunked\r\n\r\n"
            + _chunk(1)
        )
        await _settle(app)
        await _drain_until_closed(proto, transport, b"1\r\nx\r\n", 40)
        assert not transport.is_closing()
    finally:
        await _finish(app, transport)


# --- Chunk overhead (Go's CVE-2023-39326 rule) ---------------------------------


def _pieces(data: bytes, split: str) -> list[bytes]:
    if split == "whole":
        return [data]
    if split == "parts":
        return [data[i : i + 1000] for i in range(0, len(data), 1000)]
    return [data[i : i + 1] for i in range(len(data))]


SPLITS = ["whole", "parts", "bytes"]


@pytest.mark.parametrize("split", SPLITS)
@pytest.mark.parametrize("reading", [True, False], ids=["reading", "drain"])
async def test_tiny_chunks_with_long_extensions_are_refused(
    split: str, reading: bool
) -> None:
    """1-byte chunks, each with 200 bytes of extensions: the framing outgrows
    16 bytes plus twice the data by 16 KiB within about 90 chunks."""
    got: dict[str, object] = {}
    app = _ext_app(got) if reading else _drain_app()
    proto, transport = _attach(app)
    line = b"1;e=" + b"v" * 200 + b"\r\nx\r\n"
    body = line * 1000
    try:
        proto.data_received(
            b"POST / HTTP/1.1\r\nHost: t\r\nTransfer-Encoding: chunked\r\n\r\n"
            + (b"" if reading else _chunk(1))
        )
        await _settle(app, wait=False)
        fed = 0
        for piece in _pieces(body, split):
            if transport.is_closing() or transport.eof:
                break
            proto.data_received(piece)
            fed += len(piece)
        await _settle(app)
        assert transport.is_closing()
        if split != "whole":
            # Refused after about 90 chunks, not after all 1000.
            assert fed <= 100 * len(line) + 1000
        if reading:
            assert response_statuses(transport.writes) == [400]
            assert got.get("err") == "ClientDisconnected"
        else:
            # The response was out: only the close.
            assert response_statuses(transport.writes) == [200]
    finally:
        await _finish(app, transport)


def _upload(chunk_size: int, total: int) -> bytes:
    full, rest = divmod(total, chunk_size)
    one = b"%x\r\n" % chunk_size + b"u" * chunk_size + b"\r\n"
    tail = b"%x\r\n" % rest + b"u" * rest + b"\r\n" if rest else b""
    return one * full + tail + b"0\r\n\r\n"


@pytest.mark.parametrize("split", SPLITS)
@pytest.mark.parametrize(
    ("chunk_size", "total"), [(1, 4 * KIB), (8 * KIB, 3 << 20)], ids=["1B", "8KiB"]
)
async def test_real_chunked_uploads_still_pass(
    split: str, chunk_size: int, total: int
) -> None:
    if split == "bytes" and total > (1 << 20):
        total = 1 << 20  # one call per byte: keep the test fast
    got: dict[str, object] = {}
    app = _ext_app(got)
    proto, transport = _attach(app)
    try:
        proto.data_received(
            b"POST / HTTP/1.1\r\nHost: t\r\nTransfer-Encoding: chunked\r\n\r\n"
        )
        for piece in _pieces(_upload(chunk_size, total), split):
            proto.data_received(piece)
            if split != "bytes":
                await asyncio.sleep(0)
        await _settle(app)
        assert got == {"body": b"u" * total}
        assert response_statuses(transport.writes) == [200]
        assert not transport.is_closing()
    finally:
        await _finish(app, transport)


async def test_the_drain_cap_counts_wire_bytes() -> None:
    """1-byte chunks after the handler: 6 wire bytes per data byte. The
    drain stops near 256 KiB of wire, long before 256 KiB of data."""
    app = _drain_app()
    proto, transport = _attach(app)
    try:
        proto.data_received(
            b"POST / HTTP/1.1\r\nHost: t\r\nTransfer-Encoding: chunked\r\n\r\n"
            + _chunk(1)
        )
        await _settle(app)
        fed = 0
        block = b"1\r\nx\r\n" * 1000
        while fed < (2 << 20) and not transport.eof and not transport.is_closing():
            proto.data_received(block)
            fed += len(block)
        assert transport.eof or transport.is_closing()
        assert 250 * KIB <= fed <= 256 * KIB + len(block)
    finally:
        await _finish(app, transport)
