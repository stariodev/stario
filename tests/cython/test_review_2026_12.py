"""Regressions from the December 2026 advisory review (Stario 5.11.3)."""

from __future__ import annotations

import asyncio

import pytest

from stario import App, Route
from tests.cython import h2wire as h2
from tests.cython.http import RecordingTransport, make_protocol

REFUSED_STREAM = 0x7
SETTINGS_INITIAL_WINDOW_SIZE = 0x4
# One HPACK table entry: 32 + len("x-big") + 4000 = 4037 bytes decoded.
ENTRY = b"\x40" + h2.hpack_string(b"x-big") + h2.hpack_string(b"v" * 4000)


async def _ok(_c, w) -> None:
    w.text("ok")


def _attach_h2_zero_window(app: App, **kwargs):
    """A client that lets the server send no DATA (the responses stall)."""
    proto = make_protocol(asyncio.get_running_loop(), app, **kwargs)
    transport = RecordingTransport(proto)
    proto.connection_made(transport)
    zero = SETTINGS_INITIAL_WINDOW_SIZE.to_bytes(2, "big") + (0).to_bytes(4, "big")
    proto.data_received(h2.H2_PREFACE + h2.pack_frame(h2.TYPE_SETTINGS, 0, 0, zero))
    proto.data_received(h2.pack_frame(h2.TYPE_SETTINGS, h2.FLAG_ACK, 0))
    return proto, transport


def _request(stream_id: int, block: bytes) -> bytes:
    return h2.pack_frame(
        h2.TYPE_HEADERS, h2.FLAG_END_STREAM | h2.FLAG_END_HEADERS, stream_id, block
    )


def _frames(transport: RecordingTransport, start: int = 0) -> list[h2.H2Frame]:
    return h2.parse_frames(b"".join(transport.writes[start:]))[0]


async def _finish(app: App, transport: RecordingTransport) -> None:
    for task in list(app.tasks):
        if not task.done():
            task.cancel()
    if not transport.is_closing():
        transport.close()
    await app.drain_tasks()


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_h2_header_budget_refuses_streams_past_it() -> None:
    """HTTP/2 Bomb (Apache httpd CVE-2026-49975): streams that repeat one
    HPACK entry up to the header limit, behind a zero window. 5.11.2 kept
    256 x 64 KiB of decoded headers per connection; past 2 MiB a new stream
    is now refused, and the streams already open keep their answers."""
    app = App()
    app.add(Route("GET /"), _ok)
    proto, transport = _attach_h2_zero_window(app, max_header_bytes=64 * 1024)
    first = len(transport.writes)
    try:
        # 15 fields of 4037 bytes: ~59 KiB decoded per stream, under the limit.
        proto.data_received(
            _request(1, h2.encode_request() + ENTRY + h2.indexed(62) * 14)
        )
        block = h2.encode_request() + h2.indexed(62) * 15
        for sid in range(3, 3 + 2 * 60, 2):
            proto.data_received(_request(sid, block))
        await _settle()
        frames = _frames(transport, first)
        refused = [
            sid
            for sid in range(1, 3 + 2 * 60, 2)
            if h2.rst_code(frames, sid) == REFUSED_STREAM
        ]
        answered = [
            sid
            for sid in range(1, 3 + 2 * 60, 2)
            if h2.stream_headers_blob(frames, sid)
        ]
        # 2 MiB / ~59 KiB: the first 34 streams fit, every later one is refused.
        assert answered == list(range(1, 1 + 2 * 34, 2))
        assert refused == list(range(1 + 2 * 34, 3 + 2 * 60, 2))
        assert not transport.is_closing()
    finally:
        await _finish(app, transport)


@pytest.mark.asyncio
async def test_h2_header_budget_comes_back_when_streams_close() -> None:
    app = App()
    app.add(Route("GET /"), _ok)
    proto, transport = _attach_h2_zero_window(app, max_header_bytes=64 * 1024)
    try:
        proto.data_received(
            _request(1, h2.encode_request() + ENTRY + h2.indexed(62) * 14)
        )
        block = h2.encode_request() + h2.indexed(62) * 15
        for sid in range(3, 71, 2):
            proto.data_received(_request(sid, block))
        await _settle()
        mark = len(transport.writes)
        proto.data_received(_request(71, block))
        await _settle()
        assert h2.rst_code(_frames(transport, mark), 71) == REFUSED_STREAM
        # The client cancels ten of the stalled streams: their bytes return.
        cancel = (0x8).to_bytes(4, "big")
        for sid in range(1, 21, 2):
            proto.data_received(h2.pack_frame(h2.TYPE_RST_STREAM, 0, sid, cancel))
        await _settle()
        mark = len(transport.writes)
        proto.data_received(_request(73, block))
        await _settle()
        frames = _frames(transport, mark)
        assert h2.rst_code(frames, 73) is None
        assert h2.stream_headers_blob(frames, 73)
    finally:
        await _finish(app, transport)


@pytest.mark.asyncio
async def test_h2_header_budget_admits_a_browser_burst() -> None:
    """256 open streams with 7 KiB of headers each (cookies) all fit."""
    app = App()
    app.add(Route("GET /"), _ok)
    proto, transport = _attach_h2_zero_window(app)
    first = len(transport.writes)
    try:
        block = h2.encode_request(extra=[(b"cookie", b"c" * 7 * 1024)])
        for sid in range(1, 513, 2):
            proto.data_received(_request(sid, block))
        await _settle()
        frames = _frames(transport, first)
        assert not [f for f in frames if f.type == h2.TYPE_RST_STREAM]
        assert all(h2.stream_headers_blob(frames, sid) for sid in range(1, 513, 2))
    finally:
        await _finish(app, transport)


@pytest.mark.asyncio
async def test_h2_one_stream_may_use_the_whole_header_limit() -> None:
    """A budget below twice the limit never refuses a lone stream."""
    app = App()
    app.add(Route("GET /"), _ok)
    proto, transport = _attach_h2_zero_window(app, max_header_bytes=4 * 1024 * 1024)
    first = len(transport.writes)
    try:
        block = h2.encode_request() + ENTRY + h2.indexed(62) * 900
        frames_out = []
        for i in range(0, len(block), 16384):
            chunk = block[i : i + 16384]
            last = i + 16384 >= len(block)
            if i == 0:
                frames_out.append(
                    h2.pack_frame(
                        h2.TYPE_HEADERS,
                        h2.FLAG_END_STREAM | (h2.FLAG_END_HEADERS if last else 0),
                        1,
                        chunk,
                    )
                )
            else:
                frames_out.append(
                    h2.pack_frame(
                        h2.TYPE_CONTINUATION,
                        h2.FLAG_END_HEADERS if last else 0,
                        1,
                        chunk,
                    )
                )
        proto.data_received(b"".join(frames_out))
        await _settle()
        frames = _frames(transport, first)
        assert h2.rst_code(frames, 1) is None
        assert h2.stream_headers_blob(frames, 1)
    finally:
        await _finish(app, transport)
