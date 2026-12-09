"""Writes to a client that left, past the 5 s grace: who raises and who warns.

In the handler's own task a write or drain raises ``ClientDisconnected``.
In another task (a broadcaster that writes to parked handlers' writers) it
does nothing, as in 5.9, and warns once per request: 6.0 raises there too.
A drain after ``end()`` never raises, as a write after it does not.
"""

from __future__ import annotations

import asyncio
import warnings

import pytest

from stario import App, Route
from stario.exceptions import ClientDisconnected
from stario_cython.protocol import Connections
from tests.cython import h2wire as h2
from tests.cython.http import DATE, RecordingTransport, make_protocol

GRACE = 5.0  # protocol.pyx GONE_WRITE_GRACE


def _attach(app: App):
    # A 1 s tick: these tests wait out the grace, and a 50 ms tick costs a
    # real-time poll of the virtual clock per tick.
    proto = make_protocol(
        asyncio.get_running_loop(),
        app,
        connections=Connections(sweep_interval=1.0, date=DATE),
        keep_alive_timeout=60.0,
    )
    transport = RecordingTransport(proto)
    proto.connection_made(transport)
    return proto, transport


def _open(proto, protocol: str, path: bytes) -> None:
    if protocol == "h2":
        proto.data_received(
            h2.H2_PREFACE
            + h2.pack_frame(h2.TYPE_SETTINGS, 0, 0)
            + h2.pack_frame(
                h2.TYPE_HEADERS,
                h2.FLAG_END_HEADERS | h2.FLAG_END_STREAM,
                1,
                h2.encode_request(path=path.decode()),
            )
        )
    else:
        proto.data_received(b"GET " + path + b" HTTP/1.1\r\nHost: t\r\n\r\n")


def _leave(proto, transport: RecordingTransport, protocol: str) -> None:
    if protocol == "h2":
        proto.data_received(
            h2.pack_frame(
                h2.TYPE_RST_STREAM, 0, 1, h2.NGHTTP2_CANCEL.to_bytes(4, "big")
            )
        )
    else:
        transport.close()


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.mark.parametrize("protocol", ["http/1.1", "h2"])
async def test_a_broadcaster_write_past_the_grace_does_nothing_and_warns_once(
    protocol: str,
) -> None:
    app = App()
    subs: list = []
    forever = asyncio.Event()

    async def sse(_c, w) -> None:
        w.headers.set("content-type", "text/event-stream")
        w.write_headers(200)
        subs.append(w)
        await forever.wait()

    app.add(Route("GET /sse"), sse)
    proto, transport = _attach(app)
    try:
        _open(proto, protocol, b"/sse")
        await _settle()
        (w,) = subs
        _leave(proto, transport, protocol)
        await _settle()
        await asyncio.sleep(GRACE + 1)

        async def broadcast() -> None:
            for _ in range(2):
                w.write(b"data: tick\n\n")
                await w.drain()

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            await asyncio.create_task(broadcast())
        # Once per request, at the broadcaster's line, however often it writes.
        assert [(x.category, x.filename) for x in caught] == [
            (DeprecationWarning, __file__)
        ]
        assert "in 6.0 it raises ClientDisconnected" in str(caught[0].message)
    finally:
        forever.set()
        await app.drain_tasks()
        transport.close()


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
async def test_a_write_past_the_grace_from_a_plain_thread_does_nothing() -> None:
    # A thread has no running loop, so asyncio.current_task() raises there:
    # it is not the handler's task, so 5.9's no-op holds.
    app = App()
    subs: list = []
    forever = asyncio.Event()

    async def sse(_c, w) -> None:
        w.write_headers(200)
        subs.append(w)
        await forever.wait()

    app.add(Route("GET /sse"), sse)
    proto, transport = _attach(app)
    try:
        _open(proto, "http/1.1", b"/sse")
        await _settle()
        (w,) = subs
        _leave(proto, transport, "http/1.1")
        await _settle()
        await asyncio.sleep(GRACE + 1)
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, w.write, b"data: tick\n\n")
    finally:
        forever.set()
        await app.drain_tasks()
        transport.close()


@pytest.mark.parametrize("protocol", ["http/1.1", "h2"])
@pytest.mark.parametrize("call", ["write", "drain"])
async def test_the_handler_own_write_past_the_grace_raises(
    protocol: str, call: str
) -> None:
    app = App()
    seen: dict[str, object] = {}

    async def stream(c, w) -> None:
        w.write_headers(200)
        while not c.disconnected:
            await asyncio.sleep(0.1)
        await asyncio.sleep(GRACE + 1)
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error")
                if call == "write":
                    w.write(b"x")
                else:
                    await w.drain()
        except ClientDisconnected:
            seen["raised"] = True
            raise

    app.add(Route("GET /s"), stream)
    proto, transport = _attach(app)
    try:
        _open(proto, protocol, b"/s")
        await _settle()
        _leave(proto, transport, protocol)
        await app.drain_tasks()
        assert seen == {"raised": True}
    finally:
        await app.drain_tasks()
        transport.close()


async def test_a_drain_after_end_does_not_raise_past_the_grace() -> None:
    """The handler answered before the body came, then the client left: a
    drain after ``end()`` returns, as a write after it does."""
    app = App()
    seen: dict[str, object] = {}

    async def answer(c, w) -> None:
        w.text("no", status=401)
        while not c.disconnected:
            await asyncio.sleep(0.1)
        await asyncio.sleep(GRACE + 1)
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
