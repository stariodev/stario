"""`H2Connection` against a hostile HTTP/2 server made of raw frames, in memory.

The server is the test (`tests/client/h2peer.py`): it feeds frames whole,
in parts and byte by byte, and reads the frames the client writes. Every
limit is measured in memory (tracemalloc), not only by its error.
"""

from __future__ import annotations

import asyncio
import gzip
import struct
import tracemalloc
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from stario.http.client._errors import ProtocolError
from stario.http.client._h2 import H2Body
from stario.http.client._models import Request, Response
from stario.http.headers import Headers
from stario_cython.client import H2Connection, H2Stream
from stario_cython.codecs import BrotliEncoder, ZstdEncoder
from stario_cython.protocol import loop_connections
from tests.client import h2peer as h2
from tests.client.h2peer import Peer


def get(peer: Peer, path: bytes = b"/", **kwargs: Any) -> H2Stream:
    headers = kwargs.pop("headers", Headers())
    return peer.conn.submit(b"GET", b"https", b"example.com", path, headers, **kwargs)


def post(peer: Peer, body: bytes) -> H2Stream:
    return peer.conn.submit(b"POST", b"https", b"example.com", b"/", Headers(), body)


def drain(stream: H2Stream) -> bytes:
    out = b""
    while (chunk := stream.read()) is not None:
        out += chunk
    return out


def answer(stream: int, body: bytes, *pairs: tuple[bytes, bytes]) -> bytes:
    return h2.headers(stream, h2.response_block(200, *pairs)) + h2.data(
        stream, body, end=True
    )


async def test_the_client_opens_with_its_preface_and_settings() -> None:
    peer = Peer(max_header_bytes=32768)
    assert peer.saw_preface
    first = peer.take()
    assert first[0].kind == h2.SETTINGS
    assert first[0].flags == 0
    values = dict(
        struct.unpack(">HI", first[0].payload[i : i + 6])
        for i in range(0, len(first[0].payload), 6)
    )
    assert values[h2.S_ENABLE_PUSH] == 0
    assert values[h2.S_INITIAL_WINDOW] == 1024 * 1024
    assert values[h2.S_MAX_HEADER_LIST] == 32768
    assert values[h2.S_MAX_CONCURRENT] == 0
    # The connection window is raised past the 64 KiB default at once.
    assert any(f.kind == h2.WINDOW_UPDATE and f.stream == 0 for f in first)
    assert not peer.conn.settings_received
    peer.start()
    assert peer.conn.settings_received
    assert any(f.kind == h2.SETTINGS and f.flags & h2.ACK for f in peer.take())


@pytest.mark.parametrize("split", [None, 7, 1])
async def test_one_outcome_however_the_bytes_are_split(split: int | None) -> None:
    peer = Peer()
    peer.start()
    a, b = get(peer, b"/a"), get(peer, b"/b")
    assert (a.stream_id, b.stream_id) == (1, 3)
    peer.feed(
        h2.headers(3, h2.response_block(201, (b"x-tag", b"b"))),
        h2.headers(1, h2.response_block(200, (b"x-tag", b"a"))),
        h2.data(1, b"first-", pad=5),
        h2.data(3, b"BBBB"),
        h2.data(1, b"of-a", end=True),
        h2.data(3, b"", end=True),
        split=split,
    )
    assert (a.status_code, b.status_code) == (200, 201)
    assert a.headers is not None
    assert a.headers.get("x-tag") == "a"
    assert b.headers is not None
    assert b.headers.get("x-tag") == "b"
    assert drain(a) == b"first-of-a"
    assert a.done
    assert drain(b) == b"BBBB"
    assert b.done
    assert a.failure is None
    assert b.failure is None
    assert a.http_version == "HTTP/2"


def _credit(frames: list[h2.Frame], stream: int = 0) -> int:
    """The window increments the client granted on `stream` in `frames`."""
    return sum(
        struct.unpack(">I", f.payload)[0]
        for f in frames
        if f.kind == h2.WINDOW_UPDATE and f.stream == stream
    )


async def test_unread_streams_hold_at_most_the_connection_window() -> None:
    """200 streams nobody reads: the connection holds 16 MiB, not 200 MiB."""
    peer = Peer()
    granted = 65535 + _credit(peer.frames)
    peer.start()
    streams = [get(peer) for _ in range(200)]
    for s in streams:
        peer.feed(h2.headers(s.stream_id, h2.status()))
    peer.take()
    piece = b"x" * 16384
    fed = 0
    tracemalloc.start()
    try:
        for s in streams:
            for _ in range(64):  # each stream's whole 1 MiB window, while credit lasts
                n = min(len(piece), granted - fed)
                if n <= 0:
                    break
                peer.feed(h2.data(s.stream_id, piece[:n]))
                fed += n
        held = tracemalloc.get_traced_memory()[0]
    finally:
        tracemalloc.stop()
    assert granted == 16 * 1024 * 1024
    assert fed == granted  # the server is stopped by the connection window
    assert peer.conn.buffered == fed
    assert held < 17 * 1024 * 1024
    # Nobody read: nothing was acknowledged, for the connection or a stream.
    assert _credit(peer.frames) == 0
    assert not peer.take(h2.WINDOW_UPDATE)
    # One byte more is the server's flow-control error.
    peer.feed(h2.data(streams[17].stream_id, b"!"))
    assert peer.closed


async def test_reading_gives_the_connection_window_back() -> None:
    peer = Peer()
    peer.start()
    streams = [get(peer) for _ in range(16)]
    for s in streams:
        peer.feed(h2.headers(s.stream_id, h2.status()))
        for _ in range(64):
            peer.feed(h2.data(s.stream_id, b"x" * 16384))
    peer.take()
    assert peer.conn.buffered == 16 * 1024 * 1024
    for s in streams[:9]:  # nghttp2 acknowledges by half windows
        drain(s)
    granted = peer.take(h2.WINDOW_UPDATE)
    assert _credit(granted) >= 8 * 1024 * 1024
    assert peer.conn.buffered == 7 * 1024 * 1024
    # A reset stream gives its unread bytes back at once.
    for s in streams[9:]:
        s.reset()
    assert peer.conn.buffered == 0
    assert _credit(peer.take(h2.WINDOW_UPDATE)) >= 7 * 1024 * 1024


async def test_stalled_streams_under_the_cap_do_not_starve_another() -> None:
    peer = Peer()
    peer.start()
    stalled = [get(peer) for _ in range(12)]
    other = get(peer)
    for s in [*stalled, other]:
        peer.feed(h2.headers(s.stream_id, h2.status()))
    for s in stalled:  # 12 MiB held, under the 16 MiB connection window
        for _ in range(64):
            peer.feed(h2.data(s.stream_id, b"x" * 16384))
    assert all(s.buffered == 1024 * 1024 for s in stalled)
    # Nobody read: no stream window was acknowledged.
    assert not [f for f in peer.take(h2.WINDOW_UPDATE) if f.stream != 0]
    for _ in range(60):  # nearly 1 MiB more, on the same connection
        peer.feed(h2.data(other.stream_id, b"y" * 16384))
    peer.feed(h2.data(other.stream_id, b"", end=True))
    assert drain(other) == b"y" * 16384 * 60
    assert not peer.closed
    # Reading acknowledges the stream window.
    drain(stalled[0])
    assert [f for f in peer.take(h2.WINDOW_UPDATE) if f.stream == stalled[0].stream_id]
    # One byte past a stream's window breaks flow control: nghttp2 ends the
    # connection, and every stream on it says why.
    slow = stalled[1]
    peer.feed(h2.data(slow.stream_id, b"!"))
    assert peer.closed
    await asyncio.sleep(0)
    assert "FLOW_CONTROL_ERROR" in (slow.failure or "")


async def test_an_hpack_bomb_fails_the_stream_and_holds_no_memory() -> None:
    """A small block that decodes to megabytes: bounded by max_header_bytes as decoded."""
    peer = Peer(max_header_bytes=65536)
    peer.start()
    stream = get(peer)
    big = b"v" * 4000
    block = h2.status() + h2.literal(b"x-big", big, index=True) + h2.indexed(62) * 3000
    assert len(block) < 8192  # one frame; it decodes to about 12 MB
    tracemalloc.start()
    try:
        peer.feed(h2.headers(1, block, end=True))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert stream.closed
    assert stream.headers is None
    assert "larger than max_header_bytes" in (stream.failure or "")
    assert peak < 512 * 1024
    assert [f for f in peer.take(h2.RST_STREAM) if f.stream == 1]
    # The connection is fine; the next stream works.
    nxt = get(peer)
    peer.feed(answer(nxt.stream_id, b"ok"))
    assert drain(nxt) == b"ok"


async def test_a_continuation_flood_fails_the_connection() -> None:
    peer = Peer()
    peer.start()
    stream = get(peer)
    chunks = [h2.headers(1, h2.status(), end_headers=False)]
    chunks += [h2.continuation(1, h2.literal(b"a", b"b"), end_headers=False)] * 5000
    tracemalloc.start()
    try:
        peer.feed(*chunks)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peer.closed
    assert peak < 2 * 1024 * 1024  # the frames themselves are about 70 KB
    await asyncio.sleep(0)
    assert stream.closed
    assert "CONTINUATION" in (stream.failure or "").upper()


@pytest.mark.parametrize("flood", ["settings", "ping"])
async def test_an_ack_flood_while_the_client_cannot_write_fails_the_connection(
    flood: str,
) -> None:
    peer = Peer()
    peer.start()
    stream = get(peer)
    peer.conn.pause_writing()  # the socket is full: nothing more goes out
    frame = h2.settings() if flood == "settings" else h2.ping()
    tracemalloc.start()
    try:
        peer.feed(frame * 5000)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peer.closed
    assert peak < 1024 * 1024
    await asyncio.sleep(0)
    assert stream.failure is not None


async def test_acks_flow_while_the_client_can_write() -> None:
    peer = Peer()
    peer.start()
    peer.take()
    for _ in range(6):  # nghttp2 queues at most 1000 acknowledgements per read
        peer.feed(h2.ping(b"abcdefgh") * 500)
    acks = peer.take(h2.PING)
    assert len(acks) == 3000
    assert all(f.flags & h2.ACK for f in acks)
    assert not peer.closed


async def test_an_rst_flood_on_closed_streams_is_cheap_and_bounded() -> None:
    peer = Peer()
    peer.start()
    done = get(peer)
    peer.feed(answer(1, b"ok"))
    assert drain(done) == b"ok"
    tracemalloc.start()
    try:
        peer.feed(h2.rst(1, 8) * 20000)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 1024 * 1024
    # Whatever nghttp2 decides about them, nothing is delivered and nothing hangs.
    assert done.done


async def test_rst_on_a_stream_never_opened_fails_the_connection() -> None:
    peer = Peer()
    peer.start()
    stream = get(peer)
    peer.feed(h2.rst(99, 8))
    assert peer.closed
    await asyncio.sleep(0)
    assert stream.failure is not None


@pytest.mark.parametrize("name", sorted(h2.CODES))
async def test_a_reset_with_any_code_fails_that_stream_only(name: str) -> None:
    code = h2.CODES[name]
    peer = Peer()
    peer.start()
    victim, other = get(peer), get(peer)
    peer.feed(h2.rst(1, code))
    assert victim.closed
    if name == "REFUSED_STREAM":
        assert victim.retry  # not processed: safe to send again
    else:
        assert not victim.retry
        assert name in (victim.failure or "")
    assert not peer.closed
    assert other.failure is None
    peer.feed(answer(3, b"fine"))
    assert drain(other) == b"fine"


async def test_refused_after_the_head_is_not_retried() -> None:
    peer = Peer()
    peer.start()
    stream = get(peer)
    peer.feed(h2.headers(1, h2.status()), h2.rst(1, h2.CODES["REFUSED_STREAM"]))
    assert stream.closed
    assert not stream.retry
    assert "REFUSED_STREAM" in (stream.failure or "")


async def test_goaway_before_any_request_takes_no_stream() -> None:
    peer = Peer()
    peer.start()
    peer.feed(h2.goaway(0))
    assert not peer.conn.can_take
    assert peer.conn.goaway
    with pytest.raises(RuntimeError, match="cannot take a stream"):
        get(peer)


async def test_goaway_streams_above_the_last_id_are_retryable_the_rest_finish() -> None:
    peer = Peer()
    peer.start()
    first, second, third = get(peer), get(peer), get(peer)
    peer.feed(h2.headers(1, h2.status()), h2.data(1, b"par"))
    peer.feed(h2.goaway(1, 0, b"restart"))
    assert second.closed
    assert second.retry
    assert third.retry
    assert "GOAWAY" in (second.failure or "")
    assert not first.closed
    assert not first.retry
    assert not peer.conn.can_take
    peer.feed(h2.data(1, b"tial", end=True))
    assert drain(first) == b"partial"
    assert first.done
    # The last stream ended: the session is over and the connection closes.
    assert peer.closed


async def test_goaway_with_an_error_says_so_on_the_streams_it_ends() -> None:
    peer = Peer()
    peer.start()
    stream = get(peer)
    peer.feed(h2.headers(1, h2.status()), h2.goaway(1, 11, b"calm down"))
    peer.wire.close()
    await asyncio.sleep(0)
    assert "ENHANCE_YOUR_CALM" in (stream.failure or "")
    assert "calm down" in (stream.failure or "")


async def test_goaway_mid_body_lets_the_stream_finish() -> None:
    peer = Peer()
    peer.start()
    stream = get(peer)
    peer.feed(h2.headers(1, h2.status()), h2.data(1, b"a"), h2.goaway(1), h2.goaway(1))
    peer.feed(h2.data(1, b"b", end=True))
    assert drain(stream) == b"ab"
    assert stream.failure is None


async def test_data_after_end_stream_does_not_change_a_finished_response() -> None:
    peer = Peer()
    peer.start()
    stream, other = get(peer), get(peer)
    peer.feed(answer(1, b"whole"))
    peer.feed(h2.data(1, b"EXTRA"))
    assert drain(stream) == b"whole"
    assert stream.done
    assert stream.failure is None
    # Whatever nghttp2 does with the extra frame, it reaches no other stream.
    assert other.buffered == 0


async def test_data_on_a_stream_the_client_reset_is_dropped_and_credited() -> None:
    peer = Peer()
    peer.start()
    stream = get(peer)
    peer.feed(h2.headers(1, h2.status()))
    stream.reset()
    assert [f for f in peer.take(h2.RST_STREAM) if f.stream == 1]
    for _ in range(300):  # 4.9 MB, past the connection window: credited anyway
        peer.feed(h2.data(1, b"z" * 16384))
    assert stream.buffered == 0
    nxt = get(peer)
    peer.feed(answer(nxt.stream_id, b"still fine"))
    assert drain(nxt) == b"still fine"


async def test_data_on_an_idle_stream_fails_the_connection() -> None:
    peer = Peer()
    peer.start()
    stream = get(peer)
    peer.feed(h2.data(7, b"who asked"))
    assert peer.closed
    await asyncio.sleep(0)
    assert stream.failure is not None
    assert stream.buffered == 0


async def test_window_update_overflow_fails_the_connection() -> None:
    peer = Peer()
    peer.start()
    stream = get(peer)
    peer.feed(h2.window_update(0, 0x7FFFFFFF))
    assert peer.closed
    await asyncio.sleep(0)
    assert stream.failure is not None


async def test_window_update_overflow_on_a_stream_fails_the_connection_saying_why() -> (
    None
):
    peer = Peer()
    peer.start()
    victim = peer.conn.submit(
        b"POST", b"https", b"example.com", b"/", Headers(), streaming=True
    )
    other = get(peer)
    peer.feed(h2.window_update(1, 0x7FFFFFFF))
    assert peer.closed  # nghttp2 makes it a connection error
    await asyncio.sleep(0)
    for stream in (victim, other):
        assert "FLOW_CONTROL_ERROR" in (stream.failure or "")
        assert "window size overflow" in (stream.failure or "")


async def test_a_zero_window_holds_the_upload_and_nothing_else() -> None:
    peer = Peer()
    peer.start((h2.S_INITIAL_WINDOW, 0))
    stream = post(peer, b"b" * 100_000)
    frames = peer.take()
    assert [f for f in frames if f.kind == h2.HEADERS]
    assert not [f for f in frames if f.kind == h2.DATA]
    peer.feed(h2.window_update(1, 10))
    assert [len(f.payload) for f in peer.take(h2.DATA)] == [10]
    assert not stream.closed


async def test_a_pushed_stream_before_our_settings_ack_is_reset() -> None:
    peer = Peer()
    stream = get(peer)
    peer.feed(h2.settings())  # no ACK of the client's SETTINGS yet
    peer.feed(h2.push_promise(1, 2, h2.literal(b":path", b"/pushed")))
    resets = peer.take(h2.RST_STREAM)
    assert [f.stream for f in resets] == [2]
    assert not peer.closed
    peer.feed(answer(1, b"real"))
    assert drain(stream) == b"real"


async def test_a_pushed_stream_after_our_settings_ack_fails_the_connection() -> None:
    peer = Peer()
    peer.start()
    stream = get(peer)
    peer.feed(h2.push_promise(1, 2, h2.literal(b":path", b"/pushed")))
    assert peer.closed
    await asyncio.sleep(0)
    assert stream.failure is not None


@pytest.mark.parametrize("limit", [0, 1])
async def test_max_concurrent_streams(limit: int) -> None:
    peer = Peer()
    peer.start((h2.S_MAX_CONCURRENT, limit))
    assert peer.conn.remote_max_streams == limit
    if limit == 0:
        assert not peer.conn.can_take
        return
    one = get(peer)
    assert not peer.conn.can_take
    peer.feed(answer(1, b"1"))
    assert one.closed
    assert peer.conn.can_take


async def test_a_head_larger_than_max_header_bytes_fails_the_stream() -> None:
    peer = Peer(max_header_bytes=4096)
    peer.start()
    stream = get(peer)
    block = h2.response_block(200, *[(b"x-h%d" % i, b"v" * 100) for i in range(40)])
    peer.feed(h2.headers(1, block, end=True))
    assert stream.headers is None
    assert "max_header_bytes" in (stream.failure or "")


async def test_trailers_are_dropped_and_bounded() -> None:
    peer = Peer(max_header_bytes=4096)
    peer.start()
    ok, big = get(peer), get(peer)
    peer.feed(
        h2.headers(1, h2.status()),
        h2.data(1, b"body"),
        h2.headers(1, h2.literal(b"x-trailer", b"t"), end=True),
    )
    assert drain(ok) == b"body"
    assert ok.done
    assert ok.headers is not None
    assert "x-trailer" not in ok.headers
    peer.feed(
        h2.headers(3, h2.status()),
        h2.headers(3, h2.literal(b"x-t", b"t" * 5000), end=True),
    )
    assert "trailers" in (big.failure or "")


async def test_more_than_ten_interim_responses_fail() -> None:
    peer = Peer()
    peer.start()
    ok, bad = get(peer), get(peer)
    peer.feed(*[h2.headers(1, h2.status(103))] * 10, answer(1, b"ok"))
    assert drain(ok) == b"ok"
    peer.feed(*[h2.headers(3, h2.status(103))] * 11)
    assert "interim" in (bad.failure or "")


async def test_a_long_header_name_fails_the_stream() -> None:
    peer = Peer()
    peer.start()
    stream = get(peer)
    peer.feed(h2.headers(1, h2.status() + h2.literal(b"n" * 300, b"v"), end=True))
    assert "longer than 253" in (stream.failure or "")


async def test_bad_request_bytes_are_refused_before_anything_is_sent() -> None:
    peer = Peer()
    peer.start()
    peer.take()
    bad_value = Headers()
    bad_value.unsafe_add(b"x-a", b"one\r\ntwo")
    host = Headers()
    host.set("host", "evil.example")
    cases: list[tuple[bytes, bytes, bytes, Headers]] = [
        (b"GE T", b"example.com", b"/", Headers()),
        (b"GET", b"example.com", b"/a b", Headers()),
        (b"GET", b"exa mple.com", b"/", Headers()),
        (b"GET", b"example.com/x", b"/", Headers()),
        (b"GET", b"example.com", b"/", bad_value),
        (b"GET", b"example.com", b"/", host),
    ]
    for method, authority, path, headers in cases:
        with pytest.raises(ValueError, match=r"Invalid|yourself"):
            peer.conn.submit(method, b"https", authority, path, headers)
    assert peer.take() == []
    assert peer.conn.active == 0


async def test_a_silent_connection_is_pinged_then_failed() -> None:
    loop = asyncio.get_running_loop()
    peer = Peer(ping_after=15.0, ping_timeout=15.0)
    connections = loop_connections(loop)
    connections.watch(peer.conn, loop)
    try:
        peer.start()
        stream = get(peer)
        peer.take()
        await asyncio.sleep(14.0)
        assert not peer.take(h2.PING)  # never early
        await asyncio.sleep(2.5)
        pings = peer.take(h2.PING)
        assert len(pings) == 1
        assert not pings[0].flags & h2.ACK
        # An answer keeps it alive; the next silence pings again.
        peer.feed(h2.ping(pings[0].payload, ack=True))
        again: list[h2.Frame] = []
        while not again:
            await asyncio.sleep(0.25)
            again = peer.take(h2.PING)
        sent_at = loop.time()
        await asyncio.sleep(14.5)
        assert not peer.closed  # never early
        await asyncio.sleep(2.0)  # at most one tick late
        assert peer.closed
        assert loop.time() - sent_at < 17.0
        await asyncio.sleep(0)
        assert "PING" in (stream.failure or "")
    finally:
        connections.unwatch(peer.conn)


async def test_an_idle_connection_closes_and_is_not_pinged() -> None:
    loop = asyncio.get_running_loop()
    peer = Peer(ping_after=1.0, ping_timeout=1.0, idle_close_after=90.0)
    connections = loop_connections(loop)
    connections.watch(peer.conn, loop)
    try:
        peer.start()
        stream = get(peer)
        peer.feed(answer(1, b"x"))
        drain(stream)
        peer.take()
        await asyncio.sleep(89.0)
        assert not peer.closed
        assert not peer.take(h2.PING)
        await asyncio.sleep(3.0)
        assert peer.closed
        assert [f for f in peer.take() if f.kind == h2.GOAWAY]
    finally:
        connections.unwatch(peer.conn)


async def test_cancelling_a_stream_resets_it_and_keeps_the_connection() -> None:
    peer = Peer()
    peer.start()
    stream = get(peer)
    peer.feed(h2.headers(1, h2.status()), h2.data(1, b"part"))
    stream.reset()
    resets = peer.take(h2.RST_STREAM)
    assert [(f.stream, struct.unpack(">I", f.payload)[0]) for f in resets] == [(1, 8)]
    assert stream.buffered == 0
    assert peer.conn.can_take


async def test_a_streamed_upload_waits_for_the_window() -> None:
    peer = Peer()
    peer.start((h2.S_INITIAL_WINDOW, 1000))
    stream = peer.conn.submit(
        b"POST", b"https", b"example.com", b"/", Headers(), streaming=True
    )
    stream.send(b"a" * 300_000)
    assert stream.drain_waiter() is not None  # more queued than the window takes
    sent = sum(len(f.payload) for f in peer.take(h2.DATA))
    assert sent == 1000
    peer.feed(h2.window_update(1, 290_000), h2.window_update(0, 290_000))
    assert stream.drain_waiter() is None
    stream.send(b"b" * 10)
    stream.end_body()
    peer.feed(h2.window_update(1, 20_000), h2.window_update(0, 20_000))
    frames = peer.take(h2.DATA)
    assert sum(len(f.payload) for f in frames) + sent == 300_010
    assert frames[-1].flags & h2.END_STREAM


# -- decoding: random bodies, random frame splits, every content coding ------


def _encode(coding: str, body: bytes) -> bytes:
    if coding == "gzip":
        return gzip.compress(body)
    if coding == "br":
        enc = BrotliEncoder(4)
        return enc.finish(body)
    if coding == "zstd":
        enc = ZstdEncoder(3)
        return enc.finish(body)
    return body


@settings(
    max_examples=60,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    body=st.binary(max_size=40_000),
    coding=st.sampled_from(["identity", "gzip", "br", "zstd"]),
    frames=st.lists(st.integers(min_value=1, max_value=9000), min_size=1, max_size=8),
    split=st.integers(min_value=1, max_value=5000),
)
def test_random_bodies_and_splits_decode_to_the_same_bytes(
    body: bytes, coding: str, frames: list[int], split: int
) -> None:
    async def run() -> bytes:
        peer = Peer()
        peer.start()
        stream = get(peer)
        wire = _encode(coding, body)
        pairs = (
            () if coding == "identity" else ((b"content-encoding", coding.encode()),)
        )
        out = [h2.headers(1, h2.response_block(200, *pairs))]
        i = 0
        sizes = iter(frames * (len(wire) // max(1, min(frames)) + 2))
        while i < len(wire):
            n = next(sizes)
            out.append(h2.data(1, wire[i : i + n]))
            i += n
        out.append(h2.data(1, b"", end=True))

        async def feed() -> None:
            blob = b"".join(out)
            for j in range(0, len(blob), split):
                peer.feed(blob[j : j + split])
                await asyncio.sleep(0)

        feeder = asyncio.ensure_future(feed())
        await H2Body(stream).head(None, None)
        # The response is made when the headers are in, as the transport does.
        response = Response(
            200,
            stream.headers or Headers(),
            request=Request("GET", "https://example.com/"),
            body=H2Body(stream),
        )
        got = await response.body()
        await feeder
        return got

    assert asyncio.run(run()) == body


async def test_a_reset_mid_body_is_an_error_not_a_short_body() -> None:
    peer = Peer()
    peer.start()
    stream = get(peer)
    body = H2Body(stream)
    peer.feed(h2.headers(1, h2.status()), h2.data(1, b"half"), h2.rst(1, 2))
    await body.head(None, None)
    assert await body.next_chunk(None, None) == b"half"
    with pytest.raises(ProtocolError, match="INTERNAL_ERROR"):
        await body.next_chunk(None, None)


def test_h2connection_is_usable_without_a_loop_running() -> None:
    # Construction needs only a loop object (the pool builds it before dialing).
    loop = asyncio.new_event_loop()
    try:
        conn = H2Connection(loop)
        assert not conn.can_take
        assert conn.active == 0
    finally:
        loop.close()


async def test_credentials_are_sent_as_never_indexed_literals() -> None:
    """authorization and proxy-authorization never enter the HPACK tables
    (a compression oracle cannot recover them); cookie may."""
    peer = Peer()
    peer.start()
    peer.take()
    headers = Headers()
    headers.set("authorization", "Bearer secret-token")
    headers.set("proxy-authorization", "Basic c2VjcmV0")
    headers.set("cookie", "theme=dark")
    get(peer, headers=headers)
    (frame,) = peer.take(h2.HEADERS)
    fields = h2.hpack_fields(frame.payload)
    assert (h2.NEVER, 23) in fields  # authorization
    assert (h2.NEVER, 49) in fields  # proxy-authorization
    assert all(index not in (23, 49) for kind, index in fields if kind != h2.NEVER)


@pytest.mark.parametrize(("fields", "fits"), [(25, True), (30, False)])
async def test_max_header_bytes_counts_32_bytes_per_field(
    fields: int, fits: bool
) -> None:
    """Tiny fields cost 32 bytes each on top of their name and value (RFC 9113)."""
    peer = Peer(max_header_bytes=1024)
    peer.start()
    stream = get(peer)
    pairs = [(b"x%d" % (i % 10), b"v") for i in range(fields)]
    # :status 200 is 7 + 3 + 32 = 42; each field is 2 + 1 + 32 = 35.
    peer.feed(h2.headers(1, h2.response_block(200, *pairs), end=True))
    if fits:
        assert stream.failure is None
        assert stream.headers is not None
    else:  # 42 + 30 * 35 = 1092 > 1024, though the raw bytes are about 100
        assert "max_header_bytes" in (stream.failure or "")
