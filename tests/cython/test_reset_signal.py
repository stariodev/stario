"""A client that leaves is a signal, not a cancel, on both protocols (5.10).

An HTTP/2 RST_STREAM marks the exchange disconnected, as a lost HTTP/1.1
connection does: ``c.disconnected`` turns True, ``c.alive()`` ends its block,
writes go nowhere, and the handler runs to its end. A connection holds at most
64 handlers of reset streams; past that the oldest is cancelled, and no new
stream is ever refused for them. A ``w.write()`` or ``w.drain()`` more than
5 s after the client left raises ``ClientDisconnected``, on both protocols.
"""

from __future__ import annotations

import asyncio
import tracemalloc
from typing import Any

import pytest

from stario import App, Route
from stario.datastar import SSE
from stario.exceptions import ClientDisconnected
from stario.relay import Relay
from stario_cython.protocol import Connections
from tests.cython import h2wire as h2
from tests.cython.http import DATE, RecordingTransport, make_protocol

ENHANCE_YOUR_CALM = 0xB
# protocol.pyx: H2_MAX_CONCURRENT (SETTINGS_MAX_CONCURRENT_STREAMS),
# H2_ABANDONED_MAX and GONE_WRITE_GRACE.
STREAM_LIMIT = 256
ABANDONED_MAX = 64
GRACE = 5.0

PROTOCOLS = ["http/1.1", "h2"]


def _attach(app: App, **kwargs: Any) -> tuple[Any, RecordingTransport]:
    # A slow tick: these tests arm no timeout, and each tick costs the
    # virtual clock a real 20 ms jump.
    kwargs.setdefault("connections", Connections(sweep_interval=10.0, date=DATE))
    proto = make_protocol(asyncio.get_running_loop(), app, **kwargs)
    transport = RecordingTransport(proto)
    proto.connection_made(transport)
    return proto, transport


def _attach_h2(app: App, **kwargs: Any) -> tuple[Any, RecordingTransport]:
    proto, transport = _attach(app, **kwargs)
    proto.data_received(h2.H2_PREFACE + h2.pack_frame(h2.TYPE_SETTINGS, 0, 0))
    proto.data_received(h2.pack_frame(h2.TYPE_SETTINGS, h2.FLAG_ACK, 0))
    return proto, transport


def _frames(transport: RecordingTransport, start: int = 0) -> list[h2.H2Frame]:
    return h2.parse_frames(b"".join(transport.writes[start:]))[0]


def _get(sid: int, path: str = "/") -> bytes:
    return h2.pack_frame(
        h2.TYPE_HEADERS,
        h2.FLAG_END_HEADERS | h2.FLAG_END_STREAM,
        sid,
        h2.encode_request(path=path),
    )


def _rst(sid: int) -> bytes:
    return h2.pack_frame(
        h2.TYPE_RST_STREAM, 0, sid, h2.NGHTTP2_CANCEL.to_bytes(4, "big")
    )


class _Client:
    """One request on an in-memory connection, then the client leaves."""

    def __init__(self, app: App, protocol: str) -> None:
        self.h2 = protocol == "h2"
        if self.h2:
            self.proto, self.transport = _attach_h2(app)
        else:
            self.proto, self.transport = _attach(app)

    def get(self, path: str) -> None:
        if self.h2:
            self.proto.data_received(_get(1, path))
        else:
            self.proto.data_received(f"GET {path} HTTP/1.1\r\nHost: t\r\n\r\n".encode())

    def post(self, path: str, length: int, body: bytes) -> None:
        if self.h2:
            self.proto.data_received(
                h2.pack_frame(
                    h2.TYPE_HEADERS,
                    h2.FLAG_END_HEADERS,
                    1,
                    h2.encode_request(
                        method="POST",
                        path=path,
                        extra=[(b"content-length", str(length).encode())],
                    ),
                )
                + h2.pack_frame(
                    h2.TYPE_DATA,
                    h2.FLAG_END_STREAM if len(body) == length else 0,
                    1,
                    body,
                )
            )
        else:
            self.proto.data_received(
                f"POST {path} HTTP/1.1\r\nHost: t\r\n"
                f"Content-Length: {length}\r\n\r\n".encode()
                + body
            )

    def leave(self) -> None:
        """HTTP/2: reset the stream, the connection stays. HTTP/1.1: hang up."""
        if self.h2:
            self.proto.data_received(_rst(1))
        else:
            self.transport.close()

    def close(self) -> None:
        if not self.transport.is_closing():
            self.transport.close()


async def _finish(app: App, transport: RecordingTransport) -> None:
    for task in list(app.tasks):
        if not task.done():
            task.cancel()
    if not transport.is_closing():
        transport.close()
    await app.drain_tasks()


# --- the signal ---------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_a_handler_polling_disconnected_runs_its_code_after_the_loop(
    protocol: str,
) -> None:
    app = App()
    news = asyncio.Event()
    events: list[str] = []
    errors: list[BaseException] = []

    async def feed(c, w) -> None:
        try:
            w.headers.set("content-type", "text/event-stream")
            w.write_headers(200)
            while not c.disconnected:
                await news.wait()
                news.clear()
                # The first write after the client left: nowhere to go.
                w.write(b"data: patch\n\n")
            events.append("client left")
            w.write(b"data: late\n\n")
            w.end()
            events.append("ended")
        except BaseException as exc:
            errors.append(exc)
            raise

    app.add(Route("GET /feed"), feed)
    client = _Client(app, protocol)
    try:
        client.get("/feed")
        await asyncio.sleep(0)
        client.leave()
        await asyncio.sleep(0)
        assert events == []
        news.set()
        await asyncio.sleep(0.01)
        assert events == ["client left", "ended"]
        assert errors == []
        assert not app.tasks
    finally:
        client.close()
        await _finish(app, client.transport)


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_a_post_handler_is_not_cut_off_between_two_steps(protocol: str) -> None:
    app = App()
    steps: list[Any] = []

    async def save(c, w) -> None:
        body = await c.req.body()
        steps.append(("read", len(body)))
        await asyncio.sleep(1)
        steps.append(("saved", c.disconnected))
        w.text("saved")
        steps.append("answered")

    app.add(Route("POST /save"), save)
    client = _Client(app, protocol)
    try:
        client.post("/save", 5, b"hello")
        await asyncio.sleep(0)
        assert steps == [("read", 5)]
        client.leave()
        await asyncio.sleep(2)
        assert steps == [("read", 5), ("saved", True), "answered"]
    finally:
        client.close()
        await _finish(app, client.transport)


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_a_body_read_fails_the_same_way_on_both_protocols(
    protocol: str,
) -> None:
    app = App()
    caught: list[BaseException] = []
    after: list[str] = []

    async def upload(c, w) -> None:
        try:
            await c.req.body()
        except ClientDisconnected as exc:
            caught.append(exc)
        after.append("after")

    app.add(Route("POST /up"), upload)
    client = _Client(app, protocol)
    try:
        # Over 256 KiB: the handler starts at the headers and waits for more.
        client.post("/up", 400_000, b"x" * 1000)
        await asyncio.sleep(0)
        assert not caught
        client.leave()
        await asyncio.sleep(0.01)
        assert len(caught) == 1
        assert after == ["after"]
    finally:
        client.close()
        await _finish(app, client.transport)


@pytest.mark.asyncio
async def test_h2_alive_blocks_still_end_at_a_reset_with_no_foreign_cancel() -> None:
    app = App()
    events: list[str] = []
    errors: list[BaseException] = []

    async def scoped(c, _w) -> None:
        try:
            async with c.alive():
                await asyncio.Event().wait()
            task = asyncio.current_task()
            assert task is not None
            events.append(f"scoped after, cancelling={task.cancelling()}")
        except BaseException as exc:
            errors.append(exc)
            raise

    async def source():
        while True:
            await asyncio.sleep(0.5)
            yield "tick"

    async def iterated(c, _w) -> None:
        try:
            async for _item in c.alive(source()):
                pass
            events.append("iterated after")
        except BaseException as exc:
            errors.append(exc)
            raise

    async def late(c, _w) -> None:
        # alive() entered after the reset ends at once too.
        while not c.disconnected:
            await asyncio.sleep(0.01)
        async with c.alive():
            await asyncio.Event().wait()
        events.append("late after")

    app.add(Route("GET /scoped"), scoped)
    app.add(Route("GET /iterated"), iterated)
    app.add(Route("GET /late"), late)
    proto, transport = _attach_h2(app)
    try:
        proto.data_received(
            _get(1, "/scoped") + _get(3, "/iterated") + _get(5, "/late")
        )
        await asyncio.sleep(1.2)
        proto.data_received(_rst(1) + _rst(3) + _rst(5))
        await asyncio.sleep(0.1)
        assert sorted(events) == [
            "iterated after",
            "late after",
            "scoped after, cancelling=0",
        ]
        assert errors == []
        assert not app.tasks
    finally:
        await _finish(app, transport)


@pytest.mark.asyncio
async def test_h2_datastar_relay_stream_ends_at_once_on_a_reset() -> None:
    """The Datastar SSE pattern: SSE writer, Relay subscription, alive()."""
    app = App()
    relay: Relay[str] = Relay()
    events: list[str] = []
    subscribed = asyncio.Event()

    async def room(c, w) -> None:
        sse = SSE(w)
        sse.open()
        async with relay.subscribe("room.*") as sub:
            subscribed.set()
            async for _subject, data in c.alive(sub):
                sse.patch_signals({"last": data})
        events.append(f"left, subscribed={sub.active}")

    app.add(Route("GET /room"), room)
    proto, transport = _attach_h2(app)
    first = len(transport.writes)
    try:
        proto.data_received(_get(1, "/room"))
        await asyncio.wait_for(subscribed.wait(), 1)
        relay.publish("room.a", "one")
        await asyncio.sleep(0.01)
        assert b'"last":"one"' in h2.stream_data(_frames(transport, first), 1)
        proto.data_received(_rst(1))
        # One loop turn for the disconnect future's callback, one for the
        # cancel to land: no timer, no publish needed.
        for _ in range(3):
            await asyncio.sleep(0)
        assert events == ["left, subscribed=False"]
        assert not app.tasks
        assert proto.h2_abandoned == 0
    finally:
        await _finish(app, transport)


# --- the grace on writes and drains to a client that left ----------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_a_write_past_the_grace_raises_client_disconnected(
    protocol: str,
) -> None:
    """A handler that streams on without checking: its writes do nothing
    for the grace, then one raises ClientDisconnected at the call. No cancel;
    the server ends it quietly (the span is marked request.client_left)."""
    app = App()
    tasks: list[asyncio.Task[Any]] = []
    caught: list[float] = []

    async def ticker(_c, w) -> None:
        tasks.append(asyncio.current_task())  # type: ignore[arg-type]
        w.headers.set("content-type", "text/event-stream")
        loop = asyncio.get_running_loop()
        try:
            while True:
                w.write(b"data: tick\n\n")
                await asyncio.sleep(1)
        except ClientDisconnected:
            caught.append(loop.time())
            raise

    app.add(Route("GET /tick"), ticker)
    client = _Client(app, protocol)
    try:
        client.get("/tick")
        await asyncio.sleep(0.5)
        left = asyncio.get_running_loop().time()
        client.leave()
        await asyncio.sleep(GRACE - 1)
        assert not tasks[0].done(), "cut before the grace"
        await asyncio.sleep(2.5)
        assert tasks[0].done()
        assert not tasks[0].cancelled()
        assert isinstance(tasks[0].exception(), ClientDisconnected)
        assert GRACE < caught[0] - left <= GRACE + 1
        assert not app.tasks
    finally:
        client.close()
        await _finish(app, client.transport)


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_one_late_write_raises_at_the_call_and_cleanup_still_runs(
    protocol: str,
) -> None:
    """Reviewer's r2: one write 6 s after the client left. It raises
    ClientDisconnected there (the documented rule); no cancel lands later,
    so a `finally` that awaits still runs."""
    app = App()
    events: list[str] = []

    async def feed(c, w) -> None:
        w.headers.set("content-type", "text/event-stream")
        w.write_headers(200)
        try:
            while not c.disconnected:
                await asyncio.sleep(6)
                w.write(b"data: result\n\n")
            events.append("after loop")
        except ClientDisconnected:
            events.append("ClientDisconnected")
        except asyncio.CancelledError:
            events.append("CANCELLED")
            raise
        finally:
            await asyncio.sleep(0)
            events.append("cleanup done")

    app.add(Route("GET /f"), feed)
    client = _Client(app, protocol)
    try:
        client.get("/f")
        await asyncio.sleep(0.1)
        client.leave()
        await asyncio.sleep(7)
        assert events == ["ClientDisconnected", "cleanup done"]
    finally:
        client.close()
        await _finish(app, client.transport)


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_a_handler_that_only_works_is_never_cut(protocol: str) -> None:
    app = App()
    tasks: list[asyncio.Task[Any]] = []

    async def job(c, w) -> None:
        tasks.append(asyncio.current_task())  # type: ignore[arg-type]
        await asyncio.sleep(10 * GRACE)
        w.text("done")
        w.write(b"ignored")  # after respond(): nowhere to go, no error
        await asyncio.sleep(1)

    app.add(Route("GET /job"), job)
    client = _Client(app, protocol)
    try:
        client.get("/job")
        await asyncio.sleep(0)
        client.leave()
        await asyncio.sleep(10 * GRACE + 2)
        assert tasks[0].done()
        assert not tasks[0].cancelled()
        assert tasks[0].exception() is None
    finally:
        client.close()
        await _finish(app, client.transport)


# --- the stream count, the abandoned-handler cap, the reset budget -------------


@pytest.mark.asyncio
async def test_h2_a_polite_client_is_never_refused() -> None:
    """Reviewer's r1: a client that keeps its open streams inside the
    advertised limit and never resets. Handlers answer, then work on after
    the response. Their streams are closed for the client, so they hold no
    slot: every stream is answered, nothing is refused, no GOAWAY."""
    app = App()

    async def h(_c, w) -> None:
        w.text("ok")
        await asyncio.sleep(0.05)

    app.add(Route("GET /"), h)
    proto, transport = _attach_h2(app)
    sid = 1
    try:
        for _ in range(40):
            first = sid
            proto.data_received(
                b"".join(_get(s) for s in range(sid, sid + 2 * STREAM_LIMIT, 2))
            )
            sid += 2 * STREAM_LIMIT
            await asyncio.sleep(0.001)
            frames = _frames(transport)
            transport.writes.clear()
            assert not any(f.type == h2.TYPE_RST_STREAM for f in frames)
            assert not h2.has_goaway(frames)
            for s in range(first, sid, 2):
                assert h2.stream_data(frames, s) == b"ok"
        # 40 x 256 answered while up to 512 handlers ran at once.
        assert not transport.is_closing()
    finally:
        await _finish(app, transport)


@pytest.mark.asyncio
async def test_h2_handlers_left_behind_are_capped_and_new_streams_answered() -> None:
    """Reviewer's r3: SSE handlers that wait for news with no alive() and no
    c.disconnected check, opened and left by a browser. Past the cap the
    oldest is cancelled (5.9's rule); a new stream is always answered."""
    app = App()
    news = asyncio.Event()
    cancelled = 0

    async def feed(_c, w) -> None:
        nonlocal cancelled
        w.headers.set("content-type", "text/event-stream")
        w.write_headers(200)
        try:
            while True:
                await news.wait()
                w.write(b"data: x\n\n")
        except asyncio.CancelledError:
            cancelled += 1
            raise

    async def ok(_c, w) -> None:
        w.text("ok")

    app.add(Route("GET /feed"), feed)
    app.add(Route("GET /ok"), ok)
    proto, transport = _attach_h2(app)
    sid = 1
    try:
        # 90 navigations: under the reset budget's burst (and nghttp2's own
        # RST limit, which reads the wall clock).
        for _ in range(90):
            proto.data_received(_get(sid, "/feed"))
            await asyncio.sleep(0)
            proto.data_received(_rst(sid))
            sid += 2
            await asyncio.sleep(0.04)
        assert proto.h2_abandoned == ABANDONED_MAX
        assert len(app.tasks) == ABANDONED_MAX
        assert cancelled == 90 - ABANDONED_MAX
        transport.writes.clear()
        proto.data_received(_get(sid, "/ok"))
        await asyncio.sleep(0.01)
        frames = _frames(transport)
        assert h2.stream_data(frames, sid) == b"ok"
        assert not h2.has_goaway(frames)
    finally:
        await _finish(app, transport)


@pytest.mark.asyncio
async def test_h2_a_connection_with_reset_handlers_stays_open_until_they_end() -> None:
    """The idle timeout does not close a connection whose only work is
    handlers of reset streams: closing it would start their grace and cut a
    POST that is still saving."""
    app = App()
    done: list[str] = []

    async def save(_c, w) -> None:
        await asyncio.sleep(30)
        done.append("saved")
        w.text("saved")

    app.add(Route("GET /save"), save)
    proto, transport = _attach_h2(app, keep_alive_timeout=5.0)
    try:
        proto.data_received(_get(1, "/save"))
        await asyncio.sleep(0)
        proto.data_received(_rst(1))
        await asyncio.sleep(20)
        assert not transport.is_closing()
        await asyncio.sleep(15)
        assert done == ["saved"]
        assert proto.h2_abandoned == 0
    finally:
        await _finish(app, transport)


@pytest.mark.asyncio
async def test_h2_reset_handlers_are_cancelled_a_grace_after_their_connection_closes() -> (
    None
):
    app = App()
    ended: list[str] = []

    async def slow(_c, _w) -> None:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            ended.append("cancelled")
            raise

    app.add(Route("GET /"), slow)
    proto, transport = _attach_h2(
        app, connections=Connections(sweep_interval=0.5, date=DATE)
    )
    try:
        proto.data_received(_get(1) + _rst(1) + _get(3))
        await asyncio.sleep(0)
        transport.close()
        await asyncio.sleep(GRACE - 1)
        assert ended == []
        assert len(app.tasks) == 2
        await asyncio.sleep(2)
        # The reset one is cancelled; the open stream's handler (HEADERS
        # without RST) runs on, as in 5.9.
        assert ended == ["cancelled"]
        assert len(app.tasks) == 1
    finally:
        await _finish(app, transport)


@pytest.mark.asyncio
async def test_h2_rapid_reset_flood_is_bounded_and_ends_with_goaway() -> None:
    """Thousands of HEADERS + RST_STREAM against handlers that never end: the
    running handlers stay under the stream limit, memory is bounded, and the
    reset budget ends the connection with ENHANCE_YOUR_CALM."""
    app = App()
    started = 0

    async def forever(_c, _w) -> None:
        nonlocal started
        started += 1
        await asyncio.Event().wait()

    app.add(Route("GET /"), forever)
    proto, transport = _attach_h2(app)
    tracemalloc.start()
    try:
        peak_abandoned = 0
        for batch in range(0, 5000, 50):
            if transport.is_closing():
                break
            proto.data_received(
                b"".join(
                    _get(sid) + _rst(sid)
                    for sid in range(2 * batch + 1, 2 * (batch + 50) + 1, 2)
                )
            )
            peak_abandoned = max(peak_abandoned, proto.h2_abandoned)
            await asyncio.sleep(0)
        peak_memory = tracemalloc.get_traced_memory()[1]
        frames = _frames(transport)
        goaways = [f for f in frames if f.type == h2.TYPE_GOAWAY]
        assert goaways, "the connection was never limited"
        assert int.from_bytes(goaways[-1].payload[4:8], "big") == ENHANCE_YOUR_CALM
        assert transport.is_closing()
        # The burst (100) plus the batch in flight when it ran out.
        assert started <= 150
        assert peak_abandoned <= ABANDONED_MAX
        # About 400 KB measured (a task, a coroutine and an exchange per
        # started handler); 5000 streams would be far more without a bound.
        assert peak_memory < 2 * 1024 * 1024, peak_memory
    finally:
        tracemalloc.stop()
        await _finish(app, transport)


def _content_length_lie(sid: int) -> bytes:
    """MadeYouReset: DATA that ends the stream short of its content-length."""
    return h2.pack_frame(
        h2.TYPE_HEADERS,
        h2.FLAG_END_HEADERS,
        sid,
        h2.encode_request(method="POST", extra=[(b"content-length", b"300000")]),
    ) + h2.pack_frame(h2.TYPE_DATA, h2.FLAG_END_STREAM, sid, b"x")


def _bad_trailers(sid: int) -> bytes:
    """MadeYouReset: a pseudo-header in the trailers."""
    return h2.pack_frame(
        h2.TYPE_HEADERS,
        h2.FLAG_END_HEADERS,
        sid,
        h2.encode_request(method="POST"),
    ) + h2.pack_frame(
        h2.TYPE_HEADERS,
        h2.FLAG_END_HEADERS | h2.FLAG_END_STREAM,
        sid,
        h2.literal_name(h2.IDX_PATH_SLASH, b"/again"),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", [_content_length_lie, _bad_trailers])
async def test_h2_made_you_reset_against_running_handlers_is_bounded(shape) -> None:
    app = App()
    started = 0

    async def forever(_c, _w) -> None:
        nonlocal started
        started += 1
        await asyncio.Event().wait()

    app.add(Route("POST /"), forever)
    proto, transport = _attach_h2(app)
    try:
        peak_abandoned = 0
        for batch in range(0, 2000, 50):
            if transport.is_closing():
                break
            proto.data_received(
                b"".join(
                    shape(sid) for sid in range(2 * batch + 1, 2 * (batch + 50) + 1, 2)
                )
            )
            peak_abandoned = max(peak_abandoned, proto.h2_abandoned)
            await asyncio.sleep(0)
        frames = _frames(transport)
        assert h2.has_goaway(frames), "the connection was never limited"
        assert transport.is_closing()
        assert started <= 150
        assert peak_abandoned <= ABANDONED_MAX
        assert len(app.tasks) <= 150
    finally:
        await _finish(app, transport)


# --- exchanges are not reused while a handler runs ----------------------------


@pytest.mark.asyncio
async def test_h2_a_new_stream_never_gets_the_exchange_of_a_running_handler() -> None:
    app = App()
    gate = asyncio.Event()
    held: dict[str, Any] = {}
    seen: dict[int, Any] = {}

    async def hold(c, w) -> None:
        held["id"] = c._exchange_id
        held["c"] = c
        await gate.wait()
        held["still"] = c._exchange_id
        held["path"] = c.req.path
        w.text("HOLD-LATE")

    async def echo(c, w) -> None:
        n = int(c.req.query.get("n"))
        seen[n] = c._exchange_id
        await asyncio.sleep(0.01)
        w.text(f"echo-{n}")

    app.add(Route("GET /hold"), hold)
    app.add(Route("GET /echo"), echo)
    proto, transport = _attach_h2(app)
    try:
        proto.data_received(_get(1, "/hold"))
        await asyncio.sleep(0)
        proto.data_received(_rst(1))
        await asyncio.sleep(0)
        assert held["c"].disconnected
        sids = list(range(3, 43, 2))
        proto.data_received(b"".join(_get(sid, f"/echo?n={sid}") for sid in sids))
        await asyncio.sleep(0.1)
        frames = _frames(transport)
        for sid in sids:
            assert seen[sid] != held["id"]
            assert h2.stream_data(frames, sid) == f"echo-{sid}".encode()
        gate.set()
        await asyncio.sleep(0)
        assert held["still"] == held["id"]
        assert held["path"] == "/hold"
        more = list(range(43, 63, 2))
        proto.data_received(b"".join(_get(sid, f"/echo?n={sid}") for sid in more))
        await asyncio.sleep(0.1)
        frames = _frames(transport)
        assert b"HOLD-LATE" not in b"".join(f.payload for f in frames)
        assert not h2.stream_data(frames, 1)
        for sid in more:
            assert h2.stream_data(frames, sid) == f"echo-{sid}".encode()
        assert held["c"]._exchange_id is None
        assert proto.h2_abandoned == 0
    finally:
        await _finish(app, transport)


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_drain_to_a_gone_client_yields_then_raises_past_the_grace(
    protocol: str,
) -> None:
    app = App()
    seen: list[str] = []

    async def stream(_c, w) -> None:
        w.write_headers(200)
        await w.drain()
        seen.append("drained before leave")
        await asyncio.sleep(1)
        await w.drain()  # gone, inside the grace: yields once, returns
        seen.append("drained inside the grace")
        await asyncio.sleep(GRACE)
        try:
            await w.drain()
        except ClientDisconnected:
            seen.append("raised past the grace")

    app.add(Route("GET /s"), stream)
    client = _Client(app, protocol)
    try:
        client.get("/s")
        await asyncio.sleep(0.1)
        client.leave()
        await asyncio.sleep(GRACE + 2)
        assert seen == [
            "drained before leave",
            "drained inside the grace",
            "raised past the grace",
        ]
    finally:
        client.close()
        await _finish(app, client.transport)
