"""A hostile HTTP/2 server for the client's tests, built from raw frames.

No dependency: frames are packed by hand, and header blocks use HPACK's
literal and indexed forms without Huffman coding, which every decoder must
accept. The client's own frames are split by their 9-byte headers; their
header blocks are not decoded (nothing here needs them: a request is
tagged by its body, which DATA frames carry as it is).

- `Peer`: an `H2Connection` on a fake transport, fed frames by the test on
  the virtual clock (no socket).
- `serve_h2`: the same peer behind a real loopback socket, for the network
  transport (cleartext, prior knowledge).
"""

from __future__ import annotations

import asyncio
import struct
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from stario_cython.client import H2Connection

PREFACE = b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n"

DATA, HEADERS, PRIORITY, RST_STREAM, SETTINGS, PUSH_PROMISE = 0, 1, 2, 3, 4, 5
PING, GOAWAY, WINDOW_UPDATE, CONTINUATION = 6, 7, 8, 9
END_STREAM, ACK, END_HEADERS, PADDED = 0x1, 0x1, 0x4, 0x8

S_HEADER_TABLE_SIZE, S_ENABLE_PUSH, S_MAX_CONCURRENT = 1, 2, 3
S_INITIAL_WINDOW, S_MAX_FRAME, S_MAX_HEADER_LIST = 4, 5, 6

CODES = {
    "NO_ERROR": 0, "PROTOCOL_ERROR": 1, "INTERNAL_ERROR": 2,
    "FLOW_CONTROL_ERROR": 3, "SETTINGS_TIMEOUT": 4, "STREAM_CLOSED": 5,
    "FRAME_SIZE_ERROR": 6, "REFUSED_STREAM": 7, "CANCEL": 8,
    "COMPRESSION_ERROR": 9, "CONNECT_ERROR": 10, "ENHANCE_YOUR_CALM": 11,
    "INADEQUATE_SECURITY": 12, "HTTP_1_1_REQUIRED": 13,
}  # fmt: skip


# -- frames -----------------------------------------------------------------


def frame(kind: int, flags: int, stream: int, payload: bytes = b"") -> bytes:
    return (
        struct.pack(">I", len(payload))[1:]
        + bytes((kind, flags))
        + struct.pack(">I", stream & 0x7FFFFFFF)
        + payload
    )


def settings(*pairs: tuple[int, int], ack: bool = False) -> bytes:
    return frame(
        SETTINGS,
        ACK if ack else 0,
        0,
        b"".join(struct.pack(">HI", k, v) for k, v in pairs),
    )


def ping(data: bytes = b"12345678", *, ack: bool = False) -> bytes:
    return frame(PING, ACK if ack else 0, 0, data)


def goaway(last: int, code: int = 0, debug: bytes = b"") -> bytes:
    return frame(GOAWAY, 0, 0, struct.pack(">II", last, code) + debug)


def rst(stream: int, code: int) -> bytes:
    return frame(RST_STREAM, 0, stream, struct.pack(">I", code))


def window_update(stream: int, increment: int) -> bytes:
    return frame(WINDOW_UPDATE, 0, stream, struct.pack(">I", increment))


def data(stream: int, payload: bytes, *, end: bool = False, pad: int = 0) -> bytes:
    if pad:
        return frame(
            DATA,
            (END_STREAM if end else 0) | PADDED,
            stream,
            bytes((pad,)) + payload + b"\0" * pad,
        )
    return frame(DATA, END_STREAM if end else 0, stream, payload)


def headers(
    stream: int, block: bytes, *, end: bool = False, end_headers: bool = True
) -> bytes:
    flags = (END_STREAM if end else 0) | (END_HEADERS if end_headers else 0)
    return frame(HEADERS, flags, stream, block)


def continuation(stream: int, block: bytes, *, end_headers: bool = True) -> bytes:
    return frame(CONTINUATION, END_HEADERS if end_headers else 0, stream, block)


def push_promise(stream: int, promised: int, block: bytes) -> bytes:
    return frame(PUSH_PROMISE, END_HEADERS, stream, struct.pack(">I", promised) + block)


# -- HPACK, without Huffman -------------------------------------------------


def hpack_int(value: int, prefix: int, first: int = 0) -> bytes:
    limit = (1 << prefix) - 1
    if value < limit:
        return bytes((first | value,))
    out = bytearray((first | limit,))
    value -= limit
    while value >= 128:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def hpack_str(value: bytes) -> bytes:
    return hpack_int(len(value), 7) + value


def literal(name: bytes, value: bytes, *, index: bool = False) -> bytes:
    """A field with a literal name: added to the dynamic table when `index`."""
    return (b"\x40" if index else b"\x00") + hpack_str(name) + hpack_str(value)


def indexed(index: int) -> bytes:
    return hpack_int(index, 7, 0x80)


def status(code: int = 200) -> bytes:
    return literal(b":status", str(code).encode())


def response_block(code: int = 200, *pairs: tuple[bytes, bytes]) -> bytes:
    return status(code) + b"".join(literal(n, v) for n, v in pairs)


# -- reading the client's header blocks (structure only) ---------------------
#
# Each field's representation and the static-table index of its name, without
# decoding its strings (nghttp2 may Huffman-code them). Static indexes used
# here: 23 authorization, 32 cookie, 49 proxy-authorization (RFC 7541).

INDEXED, INCREMENTAL, WITHOUT, NEVER = "indexed", "incremental", "without", "never"


def _read_int(block: bytes, i: int, prefix: int) -> tuple[int, int]:
    limit = (1 << prefix) - 1
    value = block[i] & limit
    i += 1
    if value < limit:
        return value, i
    shift = 0
    while True:
        byte = block[i]
        i += 1
        value += (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            return value, i


def _skip_string(block: bytes, i: int) -> int:
    length, i = _read_int(block, i, 7)
    return i + length


def hpack_fields(block: bytes) -> list[tuple[str, int]]:
    """(representation, static name index or 0) for each field of `block`."""
    out: list[tuple[str, int]] = []
    i = 0
    while i < len(block):
        first = block[i]
        if first & 0x80:
            index, i = _read_int(block, i, 7)
            out.append((INDEXED, index))
            continue
        if first & 0x40:
            kind, prefix = INCREMENTAL, 6
        elif first & 0x20:
            _, i = _read_int(block, i, 5)  # dynamic table size update
            continue
        elif first & 0x10:
            kind, prefix = NEVER, 4
        else:
            kind, prefix = WITHOUT, 4
        index, i = _read_int(block, i, prefix)
        if index == 0:
            i = _skip_string(block, i)
        i = _skip_string(block, i)
        out.append((kind, index))
    return out


# -- reading the client's frames ----------------------------------------------


@dataclass
class Frame:
    kind: int
    flags: int
    stream: int
    payload: bytes


def split_frames(buffer: bytearray) -> list[Frame]:
    """Take every whole frame off the front of `buffer`."""
    out: list[Frame] = []
    while len(buffer) >= 9:
        length = int.from_bytes(buffer[:3], "big")
        if len(buffer) < 9 + length:
            break
        kind, flags = buffer[3], buffer[4]
        stream = int.from_bytes(buffer[5:9], "big") & 0x7FFFFFFF
        out.append(Frame(kind, flags, stream, bytes(buffer[9 : 9 + length])))
        del buffer[: 9 + length]
    return out


# -- a peer in memory ---------------------------------------------------------


class _Wire(asyncio.Transport):
    """The client's transport: what it writes is kept and split into frames."""

    def __init__(self, peer: Peer) -> None:
        super().__init__()
        self.peer = peer
        self.closing = False
        self.paused = False

    def write(self, data: Any) -> None:
        if self.closing:
            return
        self.peer.raw += bytes(data)
        self.peer.wire_bytes += len(data)
        if self.peer.raw.startswith(PREFACE):
            del self.peer.raw[: len(PREFACE)]
            self.peer.saw_preface = True
        self.peer.frames += split_frames(self.peer.raw)

    def close(self) -> None:
        if not self.closing:
            self.closing = True
            asyncio.get_running_loop().call_soon(self.peer.conn.connection_lost, None)

    def abort(self) -> None:
        self.close()

    def is_closing(self) -> bool:
        return self.closing

    def get_write_buffer_size(self) -> int:
        return 0

    def pause_reading(self) -> None:
        self.paused = True

    def resume_reading(self) -> None:
        self.paused = False


class Peer:
    """An `H2Connection` whose server is the test: `feed` frames, read `frames`."""

    def __init__(self, conn: H2Connection | None = None, **kwargs: Any) -> None:
        loop = asyncio.get_running_loop()
        self.conn = conn if conn is not None else H2Connection(loop, **kwargs)
        self.raw = bytearray()
        self.frames: list[Frame] = []
        self.wire_bytes = 0
        self.saw_preface = False
        self.wire = _Wire(self)
        self.conn.connection_made(self.wire)

    def feed(self, *chunks: bytes, split: int | None = None) -> None:
        """Hand server bytes to the client: whole, or in pieces of `split` bytes."""
        blob = b"".join(chunks)
        if split is None:
            self.conn.data_received(blob)
            return
        for i in range(0, len(blob), split):
            self.conn.data_received(blob[i : i + split])

    def start(self, *pairs: tuple[int, int]) -> None:
        """The server's preface: SETTINGS (with `pairs`), and an ACK of the client's."""
        self.feed(settings(*pairs), settings(ack=True))

    def take(self, kind: int | None = None) -> list[Frame]:
        """The client's frames so far (of one kind), removed from `frames`."""
        if kind is None:
            out, self.frames = self.frames, []
            return out
        out = [f for f in self.frames if f.kind == kind]
        self.frames = [f for f in self.frames if f.kind != kind]
        return out

    @property
    def closed(self) -> bool:
        return self.wire.closing


# -- a peer on a socket -------------------------------------------------------


@dataclass
class H2Server:
    port: int
    connections: int = 0
    seen: list[list[Frame]] = field(default_factory=list)

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"


class Conn:
    """One accepted connection, frame by frame."""

    def __init__(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self.reader = reader
        self.writer = writer
        self.buffer = bytearray()
        self.log: list[Frame] = []

    async def preface(self, *pairs: tuple[int, int]) -> None:
        got = await self.reader.readexactly(len(PREFACE))
        assert got == PREFACE, got
        self.send(settings(*pairs))

    async def next(self) -> Frame:
        while True:
            frames = split_frames(self.buffer)
            if frames:
                # Put back all but the first.
                rest = b"".join(
                    frame(f.kind, f.flags, f.stream, f.payload) for f in frames[1:]
                )
                self.buffer[:0] = rest
                self.log.append(frames[0])
                return frames[0]
            chunk = await self.reader.read(65536)
            if not chunk:
                raise ConnectionError("the client closed")
            self.buffer += chunk

    async def until(
        self, kind: int, *, stream: int | None = None, flags: int = 0
    ) -> Frame:
        """The next frame of `kind` (answering SETTINGS and PINGs on the way)."""
        while True:
            f = await self.next()
            if f.kind == SETTINGS and not f.flags & ACK:
                self.send(settings(ack=True))
            if f.kind == PING and not f.flags & ACK and kind != PING:
                self.send(ping(f.payload, ack=True))
            if (
                f.kind == kind
                and (stream is None or f.stream == stream)
                and (f.flags & flags) == flags
            ):
                return f

    async def request(self) -> tuple[int, bytes]:
        """The next request: its stream id and its whole body (until END_STREAM)."""
        head = await self.until(HEADERS)
        body = b""
        end = bool(head.flags & END_STREAM)
        while not end:
            f = await self.until(DATA, stream=head.stream)
            payload = f.payload
            if f.flags & PADDED:
                payload = payload[1 : len(payload) - payload[0]]
            body += payload
            end = bool(f.flags & END_STREAM)
        return head.stream, body

    def send(self, *chunks: bytes) -> None:
        self.writer.write(b"".join(chunks))

    def respond(self, stream: int, body: bytes, code: int = 200) -> None:
        self.send(
            headers(
                stream,
                response_block(code, (b"content-length", str(len(body)).encode())),
            ),
            data(stream, body, end=True),
        )


type Script = Callable[[H2Server, Conn], Awaitable[None]]


@asynccontextmanager
async def serve_h2(script: Script) -> AsyncIterator[H2Server]:
    """Run `script(server, conn)` for each connection; every socket closed at the end."""
    server_info = H2Server(port=0)
    tasks: set[asyncio.Task[Any]] = set()
    writers: set[asyncio.StreamWriter] = set()

    async def run(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        server_info.connections += 1
        task = asyncio.current_task()
        assert task is not None
        tasks.add(task)
        writers.add(writer)
        conn = Conn(reader, writer)
        server_info.seen.append(conn.log)
        try:
            await script(server_info, conn)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            tasks.discard(task)
            writers.discard(writer)
            writer.transport.abort()

    server = await asyncio.start_server(run, "127.0.0.1", 0)
    server_info.port = server.sockets[0].getsockname()[1]
    try:
        yield server_info
    finally:
        server.close()
        for task in list(tasks):
            task.cancel()
        for writer in list(writers):
            writer.transport.abort()
        if tasks:
            await asyncio.wait(list(tasks), timeout=5)
        await server.wait_closed()
