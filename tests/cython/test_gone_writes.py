"""Writes to a client that left: one rule, as in Go's net/http.

``write()``, ``drain()``, ``respond()``, ``end()`` and ``write_headers()`` to
a client that left do nothing and never raise, on HTTP/1.1 and HTTP/2, in
the handler's own task and in any other task, at any time. ``await
w.drain()`` still yields to the event loop once. ``w.disconnected`` is the
signal: False while the client is there, True once it left (an HTTP/1.1
close, an HTTP/2 RST_STREAM, a lost HTTP/2 connection), so a broadcaster
that holds only ``w`` can drop gone subscribers.
"""

from __future__ import annotations

import asyncio
import warnings
from typing import Any

import pytest

from stario import App, Route
from stario_cython.protocol import Connections
from tests.cython import h2wire as h2
from tests.cython.http import DATE, RecordingTransport, make_protocol

# Far past any timer the server keeps for a client that left (the 5 s
# cancel of reset handlers after their connection closes included).
LONG_AFTER = 60.0

# How the client leaves: an HTTP/1.1 close, an HTTP/2 RST_STREAM, or the
# HTTP/2 connection lost with the stream still open.
LEAVES = ["http/1.1", "h2-reset", "h2-lost"]


def _attach(app: App):
    # A 1 s tick: these tests wait a long virtual time, and a 50 ms tick
    # costs a real-time poll of the virtual clock per tick.
    proto = make_protocol(
        asyncio.get_running_loop(),
        app,
        connections=Connections(sweep_interval=1.0, date=DATE),
        keep_alive_timeout=600.0,
    )
    transport = RecordingTransport(proto)
    proto.connection_made(transport)
    return proto, transport


def _open(proto, leave: str, path: bytes, sid: int = 1) -> None:
    if leave.startswith("h2"):
        frames = h2.pack_frame(
            h2.TYPE_HEADERS,
            h2.FLAG_END_HEADERS | h2.FLAG_END_STREAM,
            sid,
            h2.encode_request(path=path.decode()),
        )
        if sid == 1:
            frames = h2.H2_PREFACE + h2.pack_frame(h2.TYPE_SETTINGS, 0, 0) + frames
        proto.data_received(frames)
    else:
        proto.data_received(b"GET " + path + b" HTTP/1.1\r\nHost: t\r\n\r\n")


def _leave(proto, transport: RecordingTransport, leave: str, sid: int = 1) -> None:
    if leave == "h2-reset":
        proto.data_received(
            h2.pack_frame(
                h2.TYPE_RST_STREAM, 0, sid, h2.NGHTTP2_CANCEL.to_bytes(4, "big")
            )
        )
    else:
        transport.close()


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def _drain_yields(w: Any) -> bool:
    """``await w.drain()``; True when a callback queued before it ran."""
    ran: list[bool] = []
    asyncio.get_running_loop().call_soon(ran.append, True)
    await w.drain()
    return ran == [True]


@pytest.mark.parametrize("leave", LEAVES)
async def test_the_handler_own_writes_long_after_the_client_left_do_nothing(
    leave: str,
) -> None:
    app = App()
    seen: dict[str, object] = {}

    async def stream(c, w) -> None:
        w.headers.set("content-type", "text/event-stream")
        w.write_headers(200)
        seen["before"] = w.disconnected
        while not c.disconnected:
            await asyncio.sleep(0.1)
        seen["after"] = w.disconnected
        await asyncio.sleep(LONG_AFTER)
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            for _ in range(3):
                assert w.write(b"data: tick\n\n") is w
                seen.setdefault("yields", []).append(await _drain_yields(w))  # type: ignore[union-attr]
            w.end(b"data: bye\n\n")
            w.write(b"after end")
            await w.drain()
        seen["done"] = True

    app.add(Route("GET /s"), stream)
    proto, transport = _attach(app)
    try:
        _open(proto, leave, b"/s")
        await _settle()
        _leave(proto, transport, leave)
        await app.drain_tasks()
        assert seen == {
            "before": False,
            "after": True,
            "yields": [True, True, True],
            "done": True,
        }
    finally:
        await app.drain_tasks()
        transport.close()


@pytest.mark.parametrize("leave", LEAVES)
@pytest.mark.parametrize("call", ["respond", "write_headers"])
async def test_a_late_respond_or_write_headers_does_nothing(
    leave: str, call: str
) -> None:
    app = App()
    seen: dict[str, object] = {}

    async def late(c, w) -> None:
        while not c.disconnected:
            await asyncio.sleep(0.1)
        await asyncio.sleep(LONG_AFTER)
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            if call == "respond":
                w.text("late")
            else:
                assert w.write_headers(200) is w
                w.write(b"x")
                await w.drain()
                w.end()
        seen["done"] = True

    app.add(Route("GET /late"), late)
    proto, transport = _attach(app)
    try:
        _open(proto, leave, b"/late")
        await _settle()
        _leave(proto, transport, leave)
        await app.drain_tasks()
        assert seen == {"done": True}
    finally:
        await app.drain_tasks()
        transport.close()


@pytest.mark.parametrize("leave", LEAVES)
async def test_another_task_writes_long_after_the_client_left_do_nothing(
    leave: str,
) -> None:
    app = App()
    subs: list[Any] = []
    forever = asyncio.Event()

    async def sse(_c, w) -> None:
        w.headers.set("content-type", "text/event-stream")
        w.write_headers(200)
        subs.append(w)
        await forever.wait()

    app.add(Route("GET /sse"), sse)
    proto, transport = _attach(app)
    try:
        _open(proto, leave, b"/sse")
        await _settle()
        (w,) = subs
        _leave(proto, transport, leave)
        await _settle()
        await asyncio.sleep(LONG_AFTER)

        async def broadcast() -> list[bool]:
            yields = []
            for _ in range(3):
                assert w.write(b"data: tick\n\n") is w
                yields.append(await _drain_yields(w))
            return yields

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            assert await asyncio.create_task(broadcast()) == [True, True, True]
        assert w.disconnected
    finally:
        forever.set()
        await app.drain_tasks()
        transport.close()


@pytest.mark.parametrize("leave", LEAVES)
async def test_w_disconnected_is_false_before_and_true_after_the_client_left(
    leave: str,
) -> None:
    app = App()
    subs: list[Any] = []
    forever = asyncio.Event()

    async def sse(_c, w) -> None:
        w.write_headers(200)
        subs.append(w)
        await forever.wait()

    app.add(Route("GET /sse"), sse)
    proto, transport = _attach(app)
    try:
        _open(proto, leave, b"/sse")
        await _settle()
        (w,) = subs
        assert w.disconnected is False
        assert w.server_closed is False
        _leave(proto, transport, leave)
        await _settle()
        assert w.disconnected is True
        # The client left; the server did not close the request.
        assert w.server_closed is False
    finally:
        forever.set()
        await app.drain_tasks()
        transport.close()


async def test_h2_w_disconnected_reports_the_stream_where_closing_reports_the_connection() -> (
    None
):
    """One stream reset on a connection that stays: ``w.closing`` of the
    other stream stays False, and only the reset stream reads disconnected."""
    app = App()
    subs: list[Any] = []
    forever = asyncio.Event()

    async def sse(_c, w) -> None:
        w.write_headers(200)
        subs.append(w)
        await forever.wait()

    app.add(Route("GET /sse"), sse)
    proto, transport = _attach(app)
    try:
        _open(proto, "h2-reset", b"/sse", sid=1)
        _open(proto, "h2-reset", b"/sse", sid=3)
        await _settle()
        gone, stays = subs
        _leave(proto, transport, "h2-reset", sid=1)
        await _settle()
        assert gone.disconnected is True
        assert stays.disconnected is False
        assert stays.closing is False
    finally:
        forever.set()
        await app.drain_tasks()
        transport.close()


@pytest.mark.parametrize("protocol", ["http/1.1", "h2"])
async def test_a_broadcaster_drops_gone_subscribers_by_w_disconnected(
    protocol: str,
) -> None:
    """A broadcaster that holds only ``w``: the subscriber whose client left
    reads ``w.disconnected`` and is dropped; the other one keeps getting
    events. No write raises or warns on the way."""
    app = App()
    subs: list[Any] = []
    forever = asyncio.Event()

    async def sse(_c, w) -> None:
        w.headers.set("content-type", "text/event-stream")
        w.write_headers(200)
        subs.append(w)
        await forever.wait()

    async def broadcast(event: bytes) -> None:
        for w in list(subs):
            if w.disconnected:
                subs.remove(w)
                continue
            w.write(event)
            await w.drain()

    app.add(Route("GET /sse"), sse)
    if protocol == "h2":
        # Two streams on one connection; the first one is reset.
        proto, transport = _attach(app)
        _open(proto, "h2-reset", b"/sse", sid=1)
        _open(proto, "h2-reset", b"/sse", sid=3)
        conns = [(proto, transport)]
    else:
        conns = [_attach(app), _attach(app)]
        for proto, _transport in conns:
            _open(proto, "http/1.1", b"/sse")
    try:
        await _settle()
        assert len(subs) == 2
        gone, stays = subs
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            await broadcast(b"data: one\n\n")
            if protocol == "h2":
                _leave(conns[0][0], conns[0][1], "h2-reset", sid=1)
            else:
                _leave(conns[0][0], conns[0][1], "http/1.1")
            await _settle()
            await asyncio.sleep(LONG_AFTER)
            await broadcast(b"data: two\n\n")
        assert subs == [stays]
        assert gone.disconnected
        assert not stays.disconnected
        sent = b"".join(conns[-1][1].writes)
        assert sent.count(b"data: two") == 1
    finally:
        forever.set()
        await app.drain_tasks()
        for _proto, transport in conns:
            transport.close()


async def test_a_drain_after_end_returns_long_after_the_client_left() -> None:
    """The handler answered before the body came, then the client left: a
    drain after ``end()`` returns, as a write after it does."""
    app = App()
    seen: dict[str, object] = {}

    async def answer(c, w) -> None:
        w.text("no", status=401)
        while not c.disconnected:
            await asyncio.sleep(0.1)
        await asyncio.sleep(LONG_AFTER)
        w.write(b"ignored")
        await w.drain()
        seen["done"] = True

    app.add(Route("POST /"), answer)
    proto, transport = _attach(app)
    try:
        proto.data_received(
            b"POST / HTTP/1.1\r\nHost: t\r\nTransfer-Encoding: chunked\r\n\r\n"
        )
        await _settle()
        transport.close()
        await app.drain_tasks()
        assert seen == {"done": True}
    finally:
        await app.drain_tasks()
        transport.close()
