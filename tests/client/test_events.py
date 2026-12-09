"""`EventReader` and `iter_events` follow the WHATWG event-stream rules.

The oracle is `whatwg_events` below: a plain Python reading of the HTML
standard, "Server-sent events", section "Event stream interpretation". It
decodes the whole stream at once and splits it into lines with a regular
expression, so it shares no code and no state machine with the reader.
`EventReader`, fed whole, in random parts and byte by byte, must give the
same events for any bytes. `httpx-sse`'s decoder is a second oracle when it
is installed for the run (`uv run --with httpx-sse --with httpx pytest`); it
is not a dependency.

Event shape: a dispatched event always has `data`; `event` when an event
type was set, and `id` when the last event ID is not empty.
"""

from __future__ import annotations

import gc
import os
import random
import re
import subprocess
import sys
import textwrap
import time
import tracemalloc

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from stario import App, Client, Route
from stario.http.client import AppTransport
from stario.http.client._errors import ProtocolError
from stario_cython.client import DEFAULT_MAX_EVENT_BYTES, EventReader, EventTooLarge
from stario_cython.codecs import zstd_compress

MiB = 1024 * 1024

# -- the oracle: the HTML standard, written out ----------------------------------


def whatwg_events(stream: bytes) -> list[dict[str, str]]:
    """Every event a WHATWG event source dispatches for `stream`."""
    text = stream.decode("utf-8", errors="replace")
    if text.startswith("﻿"):  # one leading BOM is ignored
        text = text[1:]
    # CRLF, LF or CR ends a line. The text after the last line end is not a
    # line yet: the stream ended before it did, so it is discarded.
    lines = re.split("\r\n|\r|\n", text)[:-1]
    events: list[dict[str, str]] = []
    data, kind, last_id = "", "", ""
    for line in lines:
        if line == "":  # dispatch the event
            if data == "":
                kind = ""
                continue
            event: dict[str, str] = {}
            if kind:
                event["event"] = kind
            event["data"] = data[:-1] if data.endswith("\n") else data
            if last_id:
                event["id"] = last_id
            events.append(event)
            data, kind = "", ""
            continue
        if line.startswith(":"):
            continue
        name, colon, value = line.partition(":")
        if colon and value.startswith(" "):
            value = value[1:]
        if name == "event":
            kind = value
        elif name == "data":
            data += value + "\n"
        elif name == "id" and "\0" not in value:
            last_id = value
        # "retry" and any other field: ignored here.
    return events


# -- feeding the reader ---------------------------------------------------------


def reader(pieces: list[bytes], limit: int = DEFAULT_MAX_EVENT_BYTES) -> list:
    out: list[list[tuple[str, str]]] = []
    r = EventReader(limit)
    for piece in pieces:
        r.feed(piece)
        while (event := r.next()) is not None:
            out.append(list(event.items()))  # the order of the keys too
    return out


def bytewise(data: bytes) -> list[bytes]:
    return [data[i : i + 1] for i in range(len(data))]


def parts(data: bytes, seed: int, most: int = 12) -> list[bytes]:
    rng = random.Random(seed)
    pieces, at = [], 0
    while at < len(data):
        step = rng.randrange(0, most)  # empty pieces too
        pieces.append(data[at : at + step])
        at += step
    return pieces


def check(data: bytes, seed: int = 0) -> list[list[tuple[str, str]]]:
    want = [list(event.items()) for event in whatwg_events(data)]
    assert reader([data]) == want
    assert reader(parts(data, seed)) == want
    assert reader(bytewise(data)) == want
    return want


_TOKENS = [
    b"data",
    b"event",
    b"id",
    b"retry",
    b"dat",
    b"Data",
    b":",
    b" ",
    b"  ",
    b"\n",
    b"\r",
    b"\r\n",
    b"\n\n",
    b"\r\r",
    b"\r\n\r\n",
    b"\t",
    b"\x00",
    b"\xef\xbb\xbf",  # BOM
    b"\xef\xbb",  # cut short
    b"\xc2\xa0",
    b"\xe2\x80",
    b"\xff",
    b"\xf0\x9f\x98\x80",
    b"x",
    b"hello",
    b'{"i":1}',
    b"message",
]

stream = st.lists(st.sampled_from(_TOKENS), max_size=80).map(b"".join)


@given(data=stream, seed=st.integers(0, 2**16))
@settings(max_examples=2000)
@example(data=b"data: a\n\r\ndata: b\n\n", seed=0)
@example(data=b"data: a\r\n\ndata: b\n\n", seed=0)
@example(data=b"data: a\r\rdata: b\r\r", seed=0)
@example(data=b"\xef\xbb\xbfdata: a\n\n", seed=0)
@example(data=b"\xef\xbbdata: a\n\n", seed=0)
@example(data=b"data:  x\n\ndata : y\n\n", seed=0)
@example(data=b"id: 1\ndata: a\n\nid: a\x00b\ndata: b\n\nid\ndata: c\n\n", seed=0)
@example(data=b"event: e\n\n: c\n\n\n\ndata\n\n", seed=0)
def test_reader_is_the_standard_on_every_split(data: bytes, seed: int) -> None:
    check(data, seed)


@given(data=st.binary(max_size=400), seed=st.integers(0, 2**16))
@settings(max_examples=1500)
def test_reader_is_the_standard_on_any_bytes(data: bytes, seed: int) -> None:
    check(data, seed)


def test_known_events() -> None:
    assert reader([b"event: ping\ndata: hello\n\n"]) == [
        [("event", "ping"), ("data", "hello")]
    ]
    assert reader([b"data: two\ndata: lines\r\n\r\n: comment\n\n"]) == [
        [("data", "two\nlines")]
    ]
    assert reader([b"data: a\r", b"\ndata: b\r", b"\r"]) == [[("data", "a\nb")]]
    assert reader([b"data:  x\n", b"\n"]) == [[("data", " x")]]
    assert reader([b"id: 7\ndata: a\n\ndata: b\n\n"]) == [
        [("data", "a"), ("id", "7")],
        [("data", "b"), ("id", "7")],
    ]
    assert reader([b"data: a\n b\n\n"]) == [[("data", "a")]]  # no continuation
    assert reader([b"data: tail with no blank line\n"]) == []


# -- the second oracle: httpx-sse, when installed for the run ------------------


def _httpx_sse_events(data: bytes) -> list[dict[str, str]]:
    from httpx_sse._decoders import SSEDecoder  # type: ignore[import-not-found]

    text = data.decode("utf-8", errors="replace").removeprefix("﻿")
    decoder, out = SSEDecoder(), []
    for line in re.split("\r\n|\r|\n", text)[:-1]:
        sse = decoder.decode(line)
        if sse is not None:
            event = {"data": sse.data}
            if sse.event != "message":
                event["event"] = sse.event
            if sse.id:
                event["id"] = sse.id
            out.append(event)
    return out


# httpx-sse also dispatches a block with no data line (data ""); WHATWG and
# EventReader do not. So every block here has a data line.
_LINE = st.one_of(
    st.tuples(st.sampled_from(["event", "id", "retry", ": c", "x"]), st.text()),
)
_BLOCK = st.tuples(st.text(), st.lists(_LINE, max_size=4)).map(
    lambda t: [("data", t[0]), *t[1]]
)


def _one_line(value: str) -> str:
    return value.replace("\r", "").replace("\n", "")


@given(
    blocks=st.lists(st.lists(_BLOCK, min_size=1, max_size=1), max_size=6),
    end=st.sampled_from(["\n", "\r\n", "\r"]),
)
@settings(max_examples=500)
def test_reader_matches_httpx_sse(blocks: list, end: str) -> None:
    pytest.importorskip("httpx_sse")
    text = "".join(
        "".join(f"{name}: {_one_line(value)}{end}" for name, value in lines) + end
        for (lines,) in blocks
    )
    data = text.encode("utf-8", errors="surrogatepass")
    got = [dict(e) for e in reader(bytewise(data))]
    for e in got:
        if e.get("event") == "message":
            del e["event"]
    assert got == _httpx_sse_events(data)


# -- time: each byte is read once -----------------------------------------------

SHAPES = {
    "continuation-like lines": b" " + b"y" * 100 + b"\n",
    "data lines": b"data: " + b"y" * 100 + b"\n",
    "many fields": b"event: e\nid: 1\nretry: 5\nfoo: bar\n",
    "comments": b": " + b"c" * 50 + b"\n",
    "CR lines": b"data: a\r",
    "high-byte names": b"\xc2\xa0x: y\n",
    "empty events": b"\n\n",
}


@pytest.mark.parametrize("shape", SHAPES)
def test_one_event_of_many_lines_is_linear(shape: str) -> None:
    """16 MB in one piece, and 1 MB in pieces of every size up to 64 KiB."""
    line = SHAPES[shape]
    big = b"data: x\n" + line * (16 * MiB // len(line)) + b"\n\n"
    t0 = time.perf_counter()
    assert reader([big], limit=1 << 40)
    assert time.perf_counter() - t0 < 3.0  # quadratic took 10 s for 8 MB
    small = b"data: x\n" + line * (MiB // len(line)) + b"\n\n"
    for size in (1, 3, 7, 100, 4096, 65536):
        t0 = time.perf_counter()
        pieces = [small[i : i + size] for i in range(0, len(small), size)]
        assert reader(pieces, limit=1 << 40)
        assert time.perf_counter() - t0 < 6.0, size


# -- memory: the limit, and what an idle stream holds ---------------------------


def test_the_limit_counts_every_held_byte() -> None:
    limit = 1000
    # A held data line counts its bytes, its line feed and 64 for its str.
    ok = b"data: " + b"x" * 900 + b"\n\n"  # 965 held, the line was 906
    assert reader([ok], limit) == [[("data", "x" * 900)]]
    for pieces in (
        [b"data: " + b"x" * 995 + b"\n\n"],  # one line over
        [b"data: " + b"x" * 500 + b"\n", b"data: " + b"x" * 500 + b"\n\n"],
        [b"event: " + b"e" * 600 + b"\ndata: " + b"x" * 400 + b"\n\n"],
        [b"x" * 600, b"x" * 600],  # a line with no end yet
        [b": " + b"c" * 1200 + b"\n"],  # a comment is a line too
    ):
        for split in (pieces, bytewise(b"".join(pieces))):
            with pytest.raises(EventTooLarge):
                reader(split, limit)
    # A dispatched event frees its bytes: many small events stay under it.
    assert len(reader([(b"data: " + b"x" * 500 + b"\n\n") * 100], limit)) == 100


def test_a_long_line_with_no_end_stays_bounded() -> None:
    r = EventReader()
    piece = b"x" * 16384
    tracemalloc.start()
    try:
        with pytest.raises(EventTooLarge):  # noqa: PT012
            for _ in range(64 * MiB // len(piece)):
                r.feed(piece)
                r.next()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 3 * MiB, peak


def _bomb_app(body: bytes, coding: str | None) -> App:
    async def bomb(c, w):
        w.headers.set("content-type", "text/event-stream")
        if coding:
            w.headers.set("content-encoding", coding)
        w.write_headers(200)
        w.write(body)
        w.end()

    app = App()
    app.add(Route("GET /bomb"), bomb)
    return app


@pytest.mark.parametrize("http2", [False, True])
async def test_a_compressed_bomb_ends_the_response_in_bounded_memory(
    http2: bool,
) -> None:
    """64 MiB of one event, 2 KB on the wire: a protocol error at 1 MiB held."""
    body = zstd_compress(b"data: " + b"x" * (64 * MiB))
    assert len(body) < 100_000
    app = _bomb_app(body, "zstd")
    async with Client(
        base_url="http://app", transport=AppTransport(app, http2=http2)
    ) as api:
        tracemalloc.start()
        try:
            async with api.stream(
                "GET", "/bomb", headers={"accept-encoding": "zstd"}
            ) as response:
                with pytest.raises(ProtocolError, match="max_event_bytes"):
                    async for _ in response.iter_events():
                        pass
                _, peak = tracemalloc.get_traced_memory()
                with pytest.raises(Exception, match="closed"):
                    await response.body()
        finally:
            tracemalloc.stop()
    assert peak < 8 * MiB, peak


async def test_max_event_bytes_is_the_callers() -> None:
    app = _bomb_app(b"data: " + b"x" * 3000 + b"\n\n", None)
    async with Client(base_url="http://app", transport=AppTransport(app)) as api:
        async with api.stream("GET", "/bomb") as response:
            events = [e async for e in response.iter_events(max_event_bytes=4096)]
        assert events == [{"data": "x" * 3000}]
        async with api.stream("GET", "/bomb") as response:
            with pytest.raises(ProtocolError):
                async for _ in response.iter_events(max_event_bytes=1024):
                    pass


def _held_by(build) -> int:
    """Bytes a reader keeps after `build(reader)`, once the caller dropped its own."""
    gc.collect()
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        r = EventReader(1 << 40)
        build(r)
        gc.collect()
        held = tracemalloc.get_traced_memory()[0] - before
    finally:
        tracemalloc.stop()
    del r
    return held


def _tail_after_many(r: EventReader) -> None:
    r.feed(b"".join(b"data: %d\n\n" % i for i in range(20000)) + b"data: 9\n")
    while r.next() is not None:
        pass


def _split_big_event(r: EventReader) -> None:
    half = b"data: " + b"x" * (2 * MiB)
    r.feed(half)
    assert r.next() is None
    r.feed(half[6:] + b"\n\n")
    event = r.next()
    assert event is not None
    assert len(event["data"]) == 4 * MiB
    assert r.next() is None


def _split_line(r: EventReader) -> None:
    r.feed(b"data: " + b"y" * 30000)
    assert r.next() is None
    r.feed(b"y" * 30000 + b"\n\n")
    assert r.next() is not None
    assert r.next() is None


@pytest.mark.parametrize(
    "scenario",
    [
        "_tail_after_many",  # the piece was 200 KB
        "_split_big_event",  # the event was 4 MB
        "_split_line",  # the line buffer grew to 64 KiB
    ],
)
def test_an_idle_stream_holds_only_the_unfinished_bytes(scenario: str) -> None:
    """Well under 1 KiB: the reader object itself is 136 bytes (152 on 3.14t)."""
    if getattr(sys, "_is_gil_enabled", lambda: True)():
        held = _held_by(globals()[scenario])
    else:
        # A free-threaded build frees list and dict memory late, once every
        # thread has passed a safe point; inside a busy test run tracemalloc
        # still counts it. A fresh process measures the reader alone.
        code = (
            f"import sys; sys.path.insert(0, {os.path.dirname(__file__)!r}); "
            f"import test_events as t; print(t._held_by(t.{scenario}))"
        )
        done = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, timeout=120
        )
        assert done.returncode == 0, done.stderr[-2000:]
        held = int(done.stdout.split()[-1])
    assert held < 1024, held


@pytest.mark.parametrize(
    "line", [b"data:\xc4\x80\n", b"data:ab\n", b"data:\xf0\x9f\x98\x80\n"]
)
def test_the_limit_bounds_memory_not_only_bytes(line: bytes) -> None:
    """Short data lines each make a str: the limit counts that too."""
    r = EventReader()
    tracemalloc.start()
    try:
        base = tracemalloc.get_traced_memory()[0]
        held = 0
        with pytest.raises(EventTooLarge):  # noqa: PT012
            while True:
                r.feed(line * 512)
                r.next()
                held = max(held, tracemalloc.get_traced_memory()[0] - base)
    finally:
        tracemalloc.stop()
    assert held < 2 * DEFAULT_MAX_EVENT_BYTES, held


def test_the_limit_must_be_positive() -> None:
    r = EventReader()
    for bad in (0, -1):
        with pytest.raises(ValueError, match="positive"):
            EventReader(bad)
        with pytest.raises(ValueError, match="positive"):
            r.limit = bad
    assert r.limit == DEFAULT_MAX_EVENT_BYTES
    r.limit = 10
    assert r.limit == 10


async def test_iter_events_refuses_a_limit_below_one() -> None:
    app = _bomb_app(b"data: a\n\ndata: b\n\n", None)
    async with Client(base_url="http://app", transport=AppTransport(app)) as api:
        async with api.stream("GET", "/bomb") as response:
            async for event in response.iter_events():
                assert event == {"data": "a"}  # the reader exists now
                break
            for bad in (0, -5):
                with pytest.raises(ValueError, match="positive"):
                    await anext(response.iter_events(max_event_bytes=bad))
            assert [e async for e in response.iter_events()] == [{"data": "b"}]
        async with api.stream("GET", "/bomb") as response:
            with pytest.raises(ValueError, match="positive"):
                await anext(response.iter_events(max_event_bytes=0))


# -- input types, threads --------------------------------------------------------


@pytest.mark.parametrize("bad", [5, [100, 97], "data: x\n\n", None, 1.5])
def test_feed_takes_only_bytes_like_pieces(bad: object) -> None:
    r = EventReader()
    with pytest.raises(TypeError):
        r.feed(bad)  # type: ignore[arg-type]
    assert r.buffered == 0


def test_a_piece_is_not_read_after_feed_returns() -> None:
    """A bytearray or memoryview that the caller changes later changes nothing."""
    for make in (bytearray, lambda b: memoryview(bytearray(b))):
        piece = make(b"data: one\n\ndata: tw")
        r = EventReader()
        r.feed(piece)
        piece[:] = b"X" * len(piece)
        assert r.next() == {"data": "one"}
        r.feed(b"o\n\n")
        assert r.next() == {"data": "two"}


@pytest.mark.skipif(
    getattr(sys, "_is_gil_enabled", lambda: True)(), reason="needs the GIL off"
)
def test_two_threads_on_one_reader_never_crash() -> None:
    script = textwrap.dedent(
        """
        import threading, time
        from stario_cython.client import EventReader
        r = EventReader(1 << 30)
        stop = False
        big = b"data: " + b"x" * 5000 + b"\\n\\ndata: " + b"y" * 3000
        def feeder():
            while not stop:
                r.feed(big); r.feed(b"\\n\\n")
        def reader():
            while not stop:
                e = r.next()
                if e is not None:
                    assert set(e["data"]) <= {"x", "y"}
        ids = b"".join(b"id: %d-%s\\ndata: x\\n\\n" % (i, b"z" * 40) for i in range(500))
        other = EventReader()
        def id_writer():
            while not stop:
                other.feed(ids)
                while other.next() is not None:
                    pass
        def getters():
            while not stop:
                v = other.last_event_id
                assert not v or v.endswith("z")
                other.limit = 1 << 20
                assert other.limit == 1 << 20
                assert other.buffered >= 0
        ts = [threading.Thread(target=f) for f in (
            feeder, reader, reader, id_writer, getters, getters
        )]
        for t in ts: t.start()
        time.sleep(3); stop = True
        for t in ts: t.join()
        print("ok")
        """
    )
    done = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 0, done.stderr[-2000:]
    assert "ok" in done.stdout


# -- through Response ------------------------------------------------------------


async def test_iter_events_through_the_client() -> None:
    async def feed(c, w):
        w.headers.set("content-type", "text/event-stream")
        w.write_headers(200)
        w.write(b"\xef\xbb\xbf: hi\nid: 1\nevent: e\ndata: a\r")
        await w.drain()
        w.write(b"\n\nevent: only\n\ndata:  b\n\n")
        w.end()

    app = App()
    app.add(Route("GET /feed"), feed)
    async with Client(base_url="http://app", transport=AppTransport(app)) as api:
        async with api.stream("GET", "/feed") as response:
            events = [e async for e in response.iter_events()]
        whole = await api.get("/feed")
        assert [e async for e in whole.iter_events()] == events
    assert events == [
        {"event": "e", "data": "a", "id": "1"},
        {"data": " b", "id": "1"},
    ]
