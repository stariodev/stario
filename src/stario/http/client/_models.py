"""`Request` and `Response`: plain values that every transport and middleware share."""

from __future__ import annotations

import codecs
import sys
import zlib
from asyncio import get_running_loop, sleep
from collections import deque
from collections.abc import AsyncIterable, AsyncIterator, Buffer
from datetime import timedelta
from functools import lru_cache
from typing import Any, Protocol, Self
from urllib.parse import urlsplit

from stario.exceptions import StarioError
from stario.http.client._cookies import set_cookie_values
from stario.http.client._errors import ClientError, ProtocolError, ResponseTooLarge
from stario.http.client._url import shown_url
from stario.http.headers import Headers
from stario.json import loads as json_loads
from stario_cython.client import (
    DEFAULT_MAX_EVENT_BYTES,
    EventReader,
    EventTooLarge,
    split_plain,
)
from stario_cython.codecs import BrotliDecoder, ZstdDecoder
from stario_cython.exchange import freeze, freeze_code

# Decoding that needs no input yields to the loop after this many bytes.
YIELD_EVERY = freeze(1024 * 1024)

# Decoded bytes per step. Decoding stops after each piece and the size limit
# is checked before the next, so a small body that inflates holds at most
# the limit plus one piece in memory.
DECODE_PIECE = freeze(64 * 1024)

# The bytes one unfinished server-sent event may hold (`iter_events`).
MAX_EVENT_BYTES = freeze(DEFAULT_MAX_EVENT_BYTES)

# The largest zstd window a response may use, as a power of two: 8 MiB (RFC 9659).
ZSTD_WINDOW_LOG_MAX = freeze(23)

# The characters one line may hold (`iter_lines`).
MAX_LINE_LENGTH = freeze(1024 * 1024)

REDIRECT_STATUSES = freeze(frozenset({301, 302, 303, 307, 308}))


class StatusError(ClientError):
    """`raise_for_status()` on a 4xx or 5xx; `response` is the response."""

    __module__ = "stario.http.client"  # the public path: repr, tracebacks, pickle

    __slots__ = ("response",)

    def __init__(self, message: str, *, response: Response) -> None:
        super().__init__(message)
        self.response = response


class Request:
    """One request as the transport will send it.

    `content` is bytes, an async iterator of bytes, or None for no body.
    HTTP/1.1 sends an async iterator chunked; with a `content-length`
    header it goes out with that length instead, on both protocols.
    `deadline` is the event loop time when the whole exchange must be over
    (`timeout` after it started); the client sets it.
    `first_url` is set on a request that follows a redirect: the URL the
    call started at (see `left_origin`).
    """

    __module__ = "stario.http.client"  # the public path: repr, tracebacks, pickle

    __slots__ = (
        "content",
        "deadline",
        "first_url",
        "headers",
        "method",
        "span",
        "stall_timeout",
        "timeout",
        "url",
    )

    def __init__(
        self,
        method: str,
        url: str,
        *,
        headers: Headers | None = None,
        content: bytes | AsyncIterable[bytes] | None = None,
        timeout: float | None = None,
        stall_timeout: float | None = None,
        deadline: float | None = None,
        span: Any = None,
        first_url: str | None = None,
    ) -> None:
        self.method = method
        self.url = url
        self.first_url = first_url
        self.headers = headers if headers is not None else Headers()
        self.content = content
        self.timeout = timeout
        self.stall_timeout = stall_timeout
        self.deadline = deadline
        self.span = span

    @property
    def path(self) -> str:
        plain = split_plain(self.url)
        if plain is not None:
            raw = plain[4]
            q = raw.find(b"?")
            return (raw[:q] if q >= 0 else raw).decode("ascii") or "/"
        return urlsplit(self.url).path or "/"

    @property
    def query_string(self) -> str:
        return urlsplit(self.url).query

    @property
    def left_origin(self) -> bool:
        """True when a redirect took this request to another origin (scheme,
        host or port) than the one its call started at.

        Client middleware runs on every hop of a redirect chain. One that
        adds a credential must not add it when this is True: the client
        dropped `authorization`, `cookie` and `proxy-authorization` for that
        hop on purpose.
        """
        first = self.first_url
        return first is not None and origin_of(first) != origin_of(self.url)

    @property
    def text(self) -> str:
        return self._bytes().decode("utf-8")

    def json(self) -> Any:
        return json_loads(self._bytes())

    def _bytes(self) -> bytes:
        if isinstance(self.content, bytes):
            return self.content
        if self.content is None:
            return b""
        raise ClientError("This request's body is a stream; it has no bytes to read.")

    def __repr__(self) -> str:
        # As in error messages: no query, fragment or credentials (they may
        # carry a key, and reprs reach logs).
        return f"<Request {self.method} {shown_url(self.url)}>"


_DEFAULT_PORTS = {"http": 80, "https": 443}


def origin_of(url: str) -> tuple[str, str, int | None]:
    """The origin of a URL: scheme, host (lowercase) and port."""
    plain = split_plain(url)
    if plain is not None:
        return (plain[0], plain[1], plain[2])
    parts = urlsplit(url)
    return (
        parts.scheme,
        (parts.hostname or "").lower(),
        parts.port or _DEFAULT_PORTS.get(parts.scheme),
    )


class Body(Protocol):
    """What a transport hands a `Response`: the body bytes as they arrive.

    `next_chunk` returns raw (still encoded) bytes, or None at the end, and
    raises `ProtocolError` or `TimeoutError`. `finish` is called after the
    body was read to the end, `close` when the caller stops early (`failed`
    when it stops because of an error); a connection that can be used again
    goes back to its pool there. `check_loop` raises `ForeignLoopError` when
    the running event loop is not the one the body's connection belongs to;
    the response calls it before every read and close.
    """

    async def next_chunk(
        self, deadline: float | None, idle: float | None
    ) -> bytes | None: ...
    def check_loop(self) -> None: ...
    async def finish(self, deadline: float | None) -> None: ...
    async def close(self, deadline: float | None, failed: bool = False) -> None: ...


def _charset(headers: Headers) -> str:
    """The text encoding a response names; `utf-8` for none or one Python cannot use.

    The name comes from the server, so it is never trusted: an unknown
    name, a codec that is not a text encoding (`zlib`, `hex`, `base64`,
    `rot13`), and a text codec that cannot read any bytes with replacement
    (`idna`, `undefined`, `punycode`, the escape codecs) all mean UTF-8.
    """
    if ct := headers.get("content-type"):
        for part in ct.split(";")[1:]:
            key, _, value = part.strip().partition("=")
            if key.lower() == "charset" and value:
                name = value.strip().strip("\"'").lower()
                if name in ("utf-8", "utf8"):
                    return "utf-8"
                return _text_encoding(name[:64])
    return "utf-8"


# Text codecs that raise, warn or refuse `errors="replace"` on some bytes.
_NOT_FOR_BODIES = frozenset(
    {"idna", "punycode", "raw-unicode-escape", "undefined", "unicode-escape"}
)


@lru_cache(maxsize=64)
def _text_encoding(name: str) -> str:
    if not name.isascii():
        return "utf-8"
    try:
        info = codecs.lookup(name)
    except LookupError:
        return "utf-8"
    if not getattr(info, "_is_text_encoding", True) or info.name in _NOT_FOR_BODIES:
        return "utf-8"
    return info.name


class _BomOrNative(codecs.IncrementalDecoder):
    """UTF-16 or UTF-32 in steps: by the BOM, else in native byte order.

    Python's incremental `utf-16` and `utf-32` decoders raise on a stream
    without a BOM, even with `errors="replace"`; `bytes.decode` reads such a
    stream in native byte order. This reads it the same way in steps.
    """

    def __init__(self, family: str, errors: str = "replace") -> None:
        super().__init__(errors)
        self._decoder = codecs.getincrementaldecoder(family)(errors)
        self._native = family + ("-le" if sys.byteorder == "little" else "-be")
        self._seen = b""  # what was fed before the BOM was decided
        self._decided = False

    def decode(self, input: Buffer, final: bool = False) -> str:
        if self._decided:
            return self._decoder.decode(input, final)
        self._seen += bytes(input)
        try:
            text = self._decoder.decode(input, final)
        except UnicodeDecodeError:  # no BOM
            self._decoder = codecs.getincrementaldecoder(self._native)(self.errors)
            self._decided = True
            seen, self._seen = self._seen, b""
            return self._decoder.decode(seen, final)
        if len(self._seen) >= 4:
            self._decided = True
            self._seen = b""
        return text


def text_decoder(encoding: str) -> codecs.IncrementalDecoder:
    """An incremental decoder with replacement for an encoding `_charset` gave."""
    if encoding in ("utf-16", "utf-32"):
        return _BomOrNative(encoding)
    return codecs.getincrementaldecoder(encoding)(errors="replace")


class _Decoder:
    """Content-Encoding decoding in bounded steps (zstd, Brotli, gzip, deflate).

    `push` hands over compressed bytes; each `step` returns at most
    `DECODE_PIECE` decoded bytes and keeps the input it has not used yet.
    gzip members that follow each other are decoded in full; any other bytes
    after the end of the stream are an error.

    `deflate` is a zlib stream (RFC 9110), but some servers send raw
    deflate. As browsers do, the first two bytes decide: a valid zlib
    header means zlib, anything else raw deflate. Nothing is decoded until
    those two bytes are in, so the outcome never depends on how the body
    was split.
    """

    __slots__ = ("_d", "_full", "_tail", "_zlib", "encoding")

    def __init__(self, encoding: str) -> None:
        self.encoding = encoding
        self._zlib = encoding in ("gzip", "deflate")
        self._tail = b""
        self._full = False
        if encoding == "gzip":
            self._d: Any = zlib.decompressobj(wbits=31)
        elif encoding == "deflate":
            self._d = None  # zlib or raw: decided by the first two bytes
        elif encoding == "br":
            self._d = BrotliDecoder()
        else:
            # RFC 9659: an HTTP zstd frame's window is at most 8 MiB (2^23).
            self._d = ZstdDecoder(ZSTD_WINDOW_LOG_MAX)

    def push(self, data: bytes) -> None:
        self._tail = self._tail + data if self._tail else data

    @property
    def has_work(self) -> bool:
        if self._d is None:  # deflate, not decided: two bytes are needed
            return len(self._tail) >= 2
        return bool(self._tail) or self._full

    def step(self) -> bytes:
        if self._d is None:
            if len(self._tail) < 2:
                return b""
            self._d = zlib.decompressobj(_deflate_wbits(self._tail))
        try:
            if self._zlib and self._d.eof:
                rest = self._tail
                if not rest:
                    self._full = False
                    return b""
                if self.encoding != "gzip":
                    raise self._broken()
                self._d = zlib.decompressobj(wbits=31)  # the next member
                self._tail = rest
            piece = self._d.decompress(self._tail, DECODE_PIECE)
        except (zlib.error, StarioError) as exc:
            if self.encoding == "zstd" and "window" in str(exc):
                raise ProtocolError(
                    "The response body is zstd with a window over 8 MiB, more "
                    "than HTTP allows (RFC 9659)",
                    help_text="The server must cap its zstd window at 2^23 "
                    "bytes; or send `accept-encoding` without zstd.",
                ) from None
            raise self._broken() from exc
        # At the end of a zlib stream CPython puts the rest of the input in
        # unused_data and (with a max_length) also in unconsumed_tail: take
        # it once, from unused_data.
        if self._zlib and self._d.eof:
            self._tail = self._d.unused_data
        else:
            self._tail = self._d.unconsumed_tail
        self._full = len(piece) >= DECODE_PIECE
        return piece

    def end(self) -> None:
        if self._d is None:  # a deflate body of one byte
            raise self._broken()
        finished = self._d.eof if self._zlib else self._d.is_finished()
        if self.has_work or not finished:
            raise self._broken()

    def _broken(self) -> ProtocolError:
        return ProtocolError(
            f"The response body is not valid {self.encoding} (corrupt, cut short, "
            "or followed by other bytes)",
            help_text="Send `accept-encoding: identity` to receive the raw bytes.",
        )


def _deflate_wbits(head: bytes) -> int:
    """zlib's `wbits` for a deflate body by its first two bytes (RFC 1950).

    A zlib header: compression method 8, a window of at most 32 KiB, and the
    two bytes a multiple of 31. Anything else is raw deflate (RFC 1951).
    """
    cmf, flg = head[0], head[1]
    if cmf & 0x0F == 8 and cmf >> 4 <= 7 and (cmf << 8 | flg) % 31 == 0:
        return zlib.MAX_WBITS
    return -zlib.MAX_WBITS


def encoding_of(headers: Headers) -> str | None:
    """The known `Content-Encoding` (gzip, deflate, br, zstd); None for identity or unknown ones."""
    values = headers.getlist("content-encoding")
    if len(values) != 1:
        return None
    encoding = values[0].strip().lower()
    return encoding if encoding in ("gzip", "deflate", "br", "zstd") else None


class Response:
    """A response: status and headers at once, the body as it is read.

    A whole request (`client.get`, …) returns it with `content` read. A
    `client.stream` block yields it at the headers; read the rest with
    `body`, `iter_bytes`, `iter_lines` or `iter_events`. Known
    `Content-Encoding`s are decoded. When the headers arrive, for a response
    that can have a body (not HEAD, 204 or 304), `Content-Encoding` and
    `Content-Length` leave `headers` (they described the encoded body), as
    in Go, and `decoded_from` names the encoding (`"gzip"`, `"br"`, ...);
    it is None for a body that is not decoded.
    """

    __module__ = "stario.http.client"  # the public path: repr, tracebacks, pickle

    decoded_from: str | None

    __slots__ = (
        "_body",
        "_closed",
        "_content",
        "_deadline",
        "_decided",
        "_decoder",
        "_ended",
        "_events",
        "_idle",
        "_line_length",
        "_line_queue",
        "_lines",
        "_lines_decoder",
        "_reading",
        "_unyielded",
        "decoded_from",
        "elapsed",
        "headers",
        "history",
        "http_version",
        "request",
        "status_code",
        "url",
    )

    def __init__(
        self,
        status_code: int,
        headers: Headers,
        *,
        request: Request,
        http_version: str = "HTTP/1.1",
        body: Body | None = None,
        content: bytes | None = None,
    ) -> None:
        self.status_code = status_code
        self.headers = headers
        self.request = request
        self.url = request.url
        self.http_version = http_version
        self.history: list[Response] = []
        self.elapsed = timedelta(0)
        self._start_body(body, content, request.deadline, request.stall_timeout)
        # Decided here, when the headers arrive, for any response that can
        # have a body (not HEAD, 204 or 304): the body is decoded, so the two
        # headers that described the encoded body go (as in Go). The decoder
        # itself is built at the first body byte, so an empty body never fails.
        if (
            body is not None
            and request.method != "HEAD"
            and status_code not in (204, 304)
        ):
            encoding = encoding_of(headers)
            if encoding is not None:
                self.decoded_from = encoding
                headers.remove("content-encoding")
                headers.remove("content-length")

    def _start_body(
        self,
        body: Body | None,
        content: bytes | None,
        deadline: float | None,
        idle: float | None,
    ) -> None:
        """Set the state the body readers use (also for subclasses with their own init)."""
        self._body = body
        self._content = content
        self._deadline = deadline
        self._idle = idle
        self._decoder: _Decoder | None = None
        self._decided = False
        self._reading = False
        self._unyielded = 0
        # The encoding the client decoded the body from, if it did: the
        # `Content-Encoding` and `Content-Length` headers are then removed
        # from `headers` (as Go does), so that they describe the body in hand.
        self.decoded_from = None
        self._ended = body is None
        self._closed = body is None
        # Read but not yet handed out: a reader that stops and starts again
        # loses nothing (input the decoder holds, a partial event or line).
        self._events: EventReader | None = None
        self._lines: list[str] | None = None  # the pieces of the line not yet ended
        self._line_length = 0  # their characters
        self._line_queue: deque[str] | None = None  # whole lines not yet handed out
        self._lines_decoder: codecs.IncrementalDecoder | None = None

    # -- the body -------------------------------------------------------------

    @property
    def content(self) -> bytes:
        if self._content is None:
            raise ClientError(
                "The response body has not been read yet.",
                help_text="Inside `client.stream(...)`, call `await response.body()` first.",
            )
        return self._content

    async def body(self) -> bytes:
        """Read the rest of the body (decoded) and return all of it."""
        if self._content is None:
            self._check_loop()
            self._content = await self._read(None)
        return self._content

    async def _read(self, limit: int | None) -> bytes:
        if self._content is not None:
            return self._content
        parts: list[bytes] = []
        size = 0
        while (piece := await self._next_piece()) is not None:
            size += len(piece)
            if limit is not None and size > limit:
                raise ResponseTooLarge(
                    f"The response body is larger than max_response_bytes ({limit} bytes)",
                    # Without the query: it may carry a key.
                    context={"url": self.url.partition("?")[0]},
                    help_text="Raise max_response_bytes, or read it with client.stream().",
                )
            parts.append(piece)
        if not parts:
            return b""
        return parts[0] if len(parts) == 1 else b"".join(parts)

    async def iter_bytes(self) -> AsyncIterator[bytes]:
        """Yield the body as it arrives, decoded.

        Stopping (`break`) and calling again goes on where it stopped. Two
        readers waiting on one response at the same time is an error.
        """
        if self._content is not None:
            if self._content:
                yield self._content
            return
        while (piece := await self._next_piece()) is not None:
            yield piece

    async def _next_piece(self) -> bytes | None:
        """The next decoded piece of the body, or None at its end."""
        self._check_loop()  # before the decoder or `_reading` is touched
        if self._reading:
            raise ClientError(
                "Another reader is already waiting on this response body.",
                help_text="Read a response from one task at a time.",
            )
        self._reading = True
        try:
            while True:
                decoder = self._decoder
                if decoder is not None and decoder.has_work:
                    # Decoding without waiting for input: let the loop run, and
                    # hold the deadline, at least once per YIELD_EVERY bytes.
                    self._unyielded += DECODE_PIECE
                    if self._unyielded >= YIELD_EVERY:
                        self._unyielded = 0
                        await sleep(0)
                        if self._deadline is not None and (
                            get_running_loop().time() >= self._deadline
                        ):
                            raise TimeoutError
                        if self._closed:
                            raise ClientError(
                                "The response was closed before its body was read."
                            )
                    if piece := decoder.step():
                        return piece
                    continue
                self._unyielded = 0
                if self._ended:
                    return None
                if self._closed or self._body is None:
                    raise ClientError(
                        "The response was closed before its body was read."
                    )
                raw = await self._body.next_chunk(self._deadline, self._idle)
                if raw is None:
                    self._ended = True
                    if decoder is not None:
                        self._decoder = None
                        decoder.end()
                    continue
                if not raw:
                    continue
                if not self._decided:
                    # Decided at the first body byte: an empty body is never decoded.
                    encoding = self.decoded_from
                    self._decoder = decoder = (
                        _Decoder(encoding) if encoding is not None else None
                    )
                    self._decided = True
                if decoder is None:
                    return raw
                decoder.push(raw)
        finally:
            self._reading = False

    async def iter_lines(
        self, *, max_line_length: int = MAX_LINE_LENGTH
    ) -> AsyncIterator[str]:
        """Yield the body as text lines, without their line endings.

        A line longer than `max_line_length` characters (1 MiB by default)
        ends the response with `ProtocolError`, however the body was split,
        so a server that never sends a line feed cannot fill memory. A body
        already read (`content`) is split without a limit. A limit below 1
        raises `ValueError`.
        """
        if max_line_length <= 0:
            raise ValueError("max_line_length must be positive")
        if self._content is not None:
            lines = self.text.split("\n")
            if lines[-1] == "":
                lines.pop()
            for line in lines:
                yield line.removesuffix("\r")
            return
        queue = self._line_queue
        if queue is None:
            queue = self._line_queue = deque()
        if self._lines is None:
            self._lines = []
        while True:
            self._check_loop()  # before the buffered lines are touched
            if self._lines_decoder is None:
                self._lines_decoder = text_decoder(_charset(self.headers))
            if queue:
                yield queue.popleft()
                continue
            chunk = await self._next_piece()
            if chunk is None:
                self._lines.append(self._lines_decoder.decode(b"", final=True))
                tail = "".join(self._lines)
                self._lines = []
                self._line_length = 0
                if tail:
                    tail = tail.removesuffix("\r")
                    if len(tail) > max_line_length:
                        raise _line_too_long(max_line_length)
                    yield tail
                return
            # Each character is looked at once: a piece is split into its
            # lines in one pass, and the open line is kept as pieces. A line
            # is measured as it is yielded, without its CR LF; the open line
            # may hold one more character, its CR.
            first, *more = self._lines_decoder.decode(chunk).split("\n")
            length = self._line_length + len(first)
            if not more:
                if length > max_line_length + 1:
                    await self._abort()
                    raise _line_too_long(max_line_length)
                if first:
                    self._lines.append(first)
                    self._line_length = length
                continue
            self._lines.append(first)
            line = "".join(self._lines).removesuffix("\r")
            last = more.pop()
            more = [piece.removesuffix("\r") for piece in more]
            if (
                len(line) > max_line_length
                or len(last) > max_line_length + 1
                or (more and max(map(len, more)) > max_line_length)
            ):
                await self._abort()
                raise _line_too_long(max_line_length)
            queue.append(line)
            queue.extend(more)
            self._lines = [last] if last else []
            self._line_length = len(last)

    async def iter_events(
        self, *, max_event_bytes: int = MAX_EVENT_BYTES
    ) -> AsyncIterator[dict[str, str]]:
        """Parse `text/event-stream` by the WHATWG rules, one dict per event.

        A dispatched event always has `data`; `event` when the server set an
        event type, and `id` when the last event ID is not empty (it carries
        over to later events). Events with no data, comments and `retry`
        are not yielded. The rules are in `stario_cython.client`
        (`EventReader`). An unfinished event that holds more than
        `max_event_bytes` ends the response with `ProtocolError`: its type,
        each data line with 65 bytes for its line feed and its `str`, and
        the line not yet ended. A limit below 1 raises `ValueError`.
        """
        if max_event_bytes <= 0:
            raise ValueError("max_event_bytes must be positive")
        if self._content is not None:
            reader = EventReader(max_event_bytes)
            reader.feed(self._content)
            while True:
                try:
                    event = reader.next()
                except EventTooLarge:
                    raise _too_large(max_event_bytes) from None
                if event is None:
                    return
                yield event
        while True:
            self._check_loop()  # before the buffered events are touched
            reader = self._events
            if reader is None:
                self._events = reader = EventReader(max_event_bytes)
            else:
                reader.limit = max_event_bytes
            try:
                event = reader.next()
            except EventTooLarge:
                await self._abort()
                raise _too_large(max_event_bytes) from None
            if event is not None:
                yield event
                continue
            chunk = await self._next_piece()
            if chunk is None:
                return
            reader.feed(chunk)

    def _owned_body(self, closing: bool) -> Body | None:
        """The body, if this loop may end the exchange; checked before anything changes.

        A body that belongs to one event loop (the network transport's) has
        `check_loop()`: it raises `ForeignLoopError` on another loop, so a
        refused close never marks the response closed, not even for a moment.
        """
        body = self._body
        if self._closed or body is None:
            return None
        self._check_loop(closing)
        return body

    def _check_loop(self, closing: bool = False) -> None:
        """Raise `ForeignLoopError` on another loop than the body's, if it has one.

        Every read and close of a body still being read calls this first,
        before any state (decoder, buffers, `_reading`, `_closed`) changes: a
        refused call leaves the owner's body whole. A finished response
        (`content` read) is plain data, and any loop may read it.

        A body without `check_loop()` cannot say which loop owns it, so it is
        never read (fail closed). It is still closed (`closing`: `aclose`, an
        abort, the exit of a `stream()` block), or its connection and the
        stream's generator would be left open.
        """
        body = self._body
        if body is None:
            return
        check = getattr(body, "check_loop", None)
        if check is None:
            if closing:
                return
            raise ClientError(
                f"The response body {type(body).__name__} has no check_loop(); "
                "a Body must raise ForeignLoopError when another event loop "
                "reads or closes it.",
            )
        check()

    async def _finish(self) -> None:
        """The body was read to the end: release the connection."""
        if (body := self._owned_body(False)) is not None:
            self._closed = True
            await body.finish(self._deadline)

    async def aclose(self) -> None:
        """Stop reading: the exchange ends here (on HTTP/1.1 the connection closes)."""
        if (body := self._owned_body(True)) is not None:
            self._closed = True
            await body.close(self._deadline)

    async def _abort(self) -> None:
        """End the exchange because of an error: nothing waits."""
        if (body := self._owned_body(True)) is not None:
            self._closed = True
            await body.close(self._deadline, failed=True)

    # -- reading the result ---------------------------------------------------

    @property
    def text(self) -> str:
        return self.content.decode(_charset(self.headers), errors="replace")

    def json(self) -> Any:
        return json_loads(self.content)

    @property
    def ok(self) -> bool:
        return self.status_code < 400

    @property
    def reason_phrase(self) -> str:
        from http import HTTPStatus

        try:
            return HTTPStatus(self.status_code).phrase
        except ValueError:
            return ""

    @property
    def is_redirect(self) -> bool:
        # An empty Location names no target: following it would repeat the request.
        return self.status_code in REDIRECT_STATUSES and bool(
            (self.headers.get("location") or "").strip()
        )

    @property
    def cookies(self) -> dict[str, str]:
        """Cookies this response set (name → value; empty values left out).

        Read as the jar reads them (RFC 6265 section 5.2): one cookie per
        `Set-Cookie` line, its value shown without quotes.
        """
        return set_cookie_values(self.headers.getlist("set-cookie"))

    def raise_for_status(self) -> Self:
        """Raise `StatusError` on a 4xx or 5xx.

        The message is the status and its reason only: a vendor's body can
        echo a token, and messages end up in logs and spans. The body stays
        on `exc.response` (read it first, inside a stream).
        """
        if self.status_code >= 400:
            raise StatusError(
                f"{self.status_code} {self.reason_phrase}".rstrip(), response=self
            )
        return self

    def __repr__(self) -> str:
        return f"<{type(self).__name__} [{self.status_code}] {shown_url(self.url)}>"


def _line_too_long(limit: int) -> ProtocolError:
    return ProtocolError(
        f"A line of the response is longer than max_line_length ({limit} "
        "characters); the response was ended.",
        help_text="Raise it with response.iter_lines(max_line_length=...).",
    )


def _too_large(limit: int) -> ProtocolError:
    return ProtocolError(
        f"A server-sent event is larger than max_event_bytes ({limit} bytes); "
        "the response was ended.",
        help_text="Raise it with response.iter_events(max_event_bytes=...).",
    )


freeze_code(globals())
