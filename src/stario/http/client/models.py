"""`Request` and `Response`: plain values that every transport and middleware share."""

from __future__ import annotations

import codecs
import zlib
from asyncio import get_running_loop, sleep
from collections import deque
from collections.abc import AsyncIterable, AsyncIterator
from datetime import timedelta
from functools import lru_cache
from http import HTTPStatus
from typing import Any, Protocol, Self
from urllib.parse import urlsplit

from stario.exceptions import StarioError
from stario.http.client.cookies import parse_set_cookie_headers
from stario.http.client.errors import ClientError, ProtocolError, ResponseTooLarge
from stario.http.headers import Headers
from stario.json import loads as json_loads
from stario_cython.client import (
    DEFAULT_MAX_EVENT_BYTES,
    EventReader,
    EventTooLarge,
    freeze,
    freeze_code,
)
from stario_cython.codecs import BrotliDecoder, ZstdDecoder

# Decoding that needs no input yields to the loop after this many bytes.
YIELD_EVERY = freeze(1024 * 1024)

# Decoded bytes per step. Decoding stops after each piece and the size limit
# is checked before the next, so a small body that inflates holds at most
# the limit plus one piece in memory.
DECODE_PIECE = freeze(64 * 1024)

# The bytes one unfinished server-sent event may hold (`iter_events`).
MAX_EVENT_BYTES = freeze(DEFAULT_MAX_EVENT_BYTES)

REDIRECT_STATUSES = freeze(frozenset({301, 302, 303, 307, 308}))


class StatusError(ClientError):
    """`raise_for_status()` on a 4xx or 5xx; `response` is the response."""

    __slots__ = ("response",)

    def __init__(self, message: str, *, response: Response) -> None:
        super().__init__(message)
        self.response = response


class Request:
    """One request as the transport will send it.

    `content` is bytes, an async iterator of bytes (sent chunked on HTTP/1.1),
    or None for no body. `deadline` is the event loop time when the whole
    exchange must be over (`timeout` after it started); the client sets it.
    """

    __slots__ = (
        "content",
        "deadline",
        "headers",
        "idle_timeout",
        "method",
        "span",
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
        idle_timeout: float | None = None,
        deadline: float | None = None,
        span: Any = None,
    ) -> None:
        self.method = method
        self.url = url
        self.headers = headers if headers is not None else Headers()
        self.content = content
        self.timeout = timeout
        self.idle_timeout = idle_timeout
        self.deadline = deadline
        self.span = span

    @property
    def path(self) -> str:
        return urlsplit(self.url).path or "/"

    @property
    def query_string(self) -> str:
        return urlsplit(self.url).query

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
        return f"<Request {self.method} {self.url}>"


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
    name, a codec that is not a text encoding (`zlib`, `hex`), and one that
    cannot decode with replacement (`idna`, `undefined`) all mean UTF-8.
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


@lru_cache(maxsize=64)
def _text_encoding(name: str) -> str:
    try:
        info = codecs.lookup(name)
        if not getattr(info, "_is_text_encoding", True):
            return "utf-8"
        # Proves the codec decodes any bytes with replacement, whole and in steps.
        b"\xff\x00a".decode(info.name, errors="replace")
        codecs.getincrementaldecoder(info.name)(errors="replace").decode(b"\xffa")
    except (LookupError, ValueError, TypeError):
        return "utf-8"
    return info.name


class _Decoder:
    """Content-Encoding decoding in bounded steps (zstd, Brotli, gzip, deflate).

    `push` hands over compressed bytes; each `step` returns at most
    `DECODE_PIECE` decoded bytes and keeps the input it has not used yet.
    gzip members that follow each other are decoded in full; any other bytes
    after the end of the stream are an error.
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
            self._d = zlib.decompressobj()
        elif encoding == "br":
            self._d = BrotliDecoder()
        else:
            self._d = ZstdDecoder()

    def push(self, data: bytes) -> None:
        self._tail = self._tail + data if self._tail else data

    @property
    def has_work(self) -> bool:
        return bool(self._tail) or self._full

    def step(self) -> bytes:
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
        finished = self._d.eof if self._zlib else self._d.is_finished()
        if self.has_work or not finished:
            raise self._broken()

    def _broken(self) -> ProtocolError:
        return ProtocolError(
            f"The response body is not valid {self.encoding} (corrupt, cut short, "
            "or followed by other bytes)",
            help_text="Send `accept-encoding: identity` to receive the raw bytes.",
        )


def decoder_for(headers: Headers) -> _Decoder | None:
    """A decoder for a known `Content-Encoding`; None for identity or unknown ones."""
    encoding = (headers.get("content-encoding") or "").strip().lower()
    if encoding in ("gzip", "deflate", "br", "zstd"):
        return _Decoder(encoding)
    return None


class Response:
    """A response: status and headers at once, the body as it is read.

    A whole request (`client.get`, …) returns it with `content` read. A
    `client.stream` block yields it at the headers; read the rest with
    `body`, `iter_bytes`, `iter_lines` or `iter_events`. Known
    `Content-Encoding`s are decoded; the header stays as the server sent it.
    """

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
        "_line_queue",
        "_lines",
        "_lines_decoder",
        "_reading",
        "_unyielded",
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
        self._body = body
        self._content = content
        self._deadline = request.deadline
        self._idle = request.idle_timeout
        self._decoder: _Decoder | None = None
        self._decided = False
        self._reading = False
        self._unyielded = 0
        self._ended = body is None
        self._closed = body is None
        # Read but not yet handed out: a reader that stops and starts again
        # loses nothing (input the decoder holds, a partial event or line).
        self._events: EventReader | None = None
        self._lines: list[str] = []  # the pieces of the line not yet ended
        self._line_queue: deque[str] = deque()  # whole lines not yet handed out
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
        parts: list[bytes] = []
        size = 0
        async for piece in self.iter_bytes():
            size += len(piece)
            if limit is not None and size > limit:
                raise ResponseTooLarge(
                    f"The response body is larger than max_response_bytes ({limit} bytes)",
                    # Without the query: it may carry a key.
                    context={"url": self.url.partition("?")[0]},
                    help_text="Raise max_response_bytes, or read it with client.stream().",
                )
            parts.append(piece)
        return b"".join(parts)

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
                if piece := decoder.step():
                    return piece
                continue
            self._unyielded = 0
            if self._ended:
                return None
            if self._closed or self._body is None:
                raise ClientError("The response was closed before its body was read.")
            if self._reading:
                raise ClientError(
                    "Another reader is already waiting on this response body.",
                    help_text="Read a response from one task at a time.",
                )
            self._reading = True
            try:
                raw = await self._body.next_chunk(self._deadline, self._idle)
            finally:
                self._reading = False
            if raw is None:
                self._ended = True
                if decoder is not None:
                    self._decoder = None
                    decoder.end()
                continue
            if not raw:
                continue
            if not self._decided:
                # Decided at the first body byte: an empty body (HEAD, 204,
                # 304) is never decoded.
                self._decoder = decoder = decoder_for(self.headers)
                self._decided = True
            if decoder is None:
                return raw
            decoder.push(raw)

    async def iter_lines(self) -> AsyncIterator[str]:
        """Yield the body as text lines, without their line endings."""
        if self._content is not None:
            lines = self.text.split("\n")
            if lines[-1] == "":
                lines.pop()
            for line in lines:
                yield line.removesuffix("\r")
            return
        queue = self._line_queue
        while True:
            self._check_loop()  # before the buffered lines are touched
            if self._lines_decoder is None:
                self._lines_decoder = codecs.getincrementaldecoder(
                    _charset(self.headers)
                )(errors="replace")
            if queue:
                yield queue.popleft()
                continue
            chunk = await self._next_piece()
            if chunk is None:
                self._lines.append(self._lines_decoder.decode(b"", final=True))
                tail = "".join(self._lines)
                self._lines = []
                if tail:
                    yield tail.removesuffix("\r")
                return
            # Each character is looked at once: a piece is split into its
            # lines in one pass, and the open line is kept as pieces.
            first, *more = self._lines_decoder.decode(chunk).split("\n")
            if not more:
                if first:
                    self._lines.append(first)
                continue
            self._lines.append(first)
            queue.append("".join(self._lines).removesuffix("\r"))
            last = more.pop()
            queue.extend(line.removesuffix("\r") for line in more)
            self._lines = [last] if last else []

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
        """Cookies this response set (name → value; empty values left out)."""
        return parse_set_cookie_headers(self.headers.getlist("set-cookie"))

    def raise_for_status(self) -> Self:
        if self.status_code >= 400:
            message = f"{self.status_code} {self.reason_phrase}"
            if self._content is not None:
                # The body is shown only when it was read; a streamed body is
                # left for the caller. A long body is cut to keep the message short.
                body = self.text
                if len(body) > 500:
                    body = body[:500] + "..."
                if body:
                    message = f"{message}: {body}"
            raise StatusError(message, response=self)
        return self

    def __repr__(self) -> str:
        return f"<{type(self).__name__} [{self.status_code}] {self.url}>"


def _too_large(limit: int) -> ProtocolError:
    return ProtocolError(
        f"A server-sent event is larger than max_event_bytes ({limit} bytes); "
        "the response was ended.",
        help_text="Raise it with response.iter_events(max_event_bytes=...).",
    )


freeze_code(globals())
