"""One HTTP/2 exchange over an `H2Connection`, on any transport.

`start_h2_request` opens the stream (headers, and a bytes body),
`send_h2_body` streams an async body with backpressure, and `H2Body` reads
the response under the request's deadlines. The network transport and
`AppTransport` share all of it; they differ in how they wait and in what
`finish` and `close` do besides ending the stream.

Ending a response early (`close`, a deadline, cancellation, the finalizer)
resets its stream with `CANCEL`; the connection stays in use.
"""

from __future__ import annotations

from asyncio import get_running_loop, shield
from collections.abc import AsyncIterable

from stario.http.client._errors import ProtocolError, foreign_loop_error
from stario.http.client._h1 import (
    Declared,
    Within,
    declared_length,
    length_error,
    wire_target,
    within,
)
from stario.http.client._models import Request
from stario.http.headers import Headers
from stario_cython.client import H2Connection, H2Stream
from stario_cython.exchange import freeze, freeze_code

# Methods whose empty body is still announced with `content-length: 0`.
_BODY_METHODS = freeze(frozenset({"POST", "PUT", "PATCH", "QUERY"}))


def start_h2_request(
    conn: H2Connection,
    request: Request,
    *,
    host: str | None = None,
    target: bytes | None = None,
    authority: bytes | None = None,
) -> tuple[H2Stream, AsyncIterable[bytes] | None]:
    """Open a stream for `request`; return it and an async body still to send.

    `host` replaces the URL's authority in `:authority`; only `TestClient`
    passes one (a test's own `host` header).
    """
    if target is None or authority is None:
        target, authority = wire_target(request.url)
    scheme = request.url.partition(":")[0].lower().encode("ascii")
    content = request.content
    stream_body: AsyncIterable[bytes] | None = None
    body: bytes | None
    if content is None:
        body = b"" if request.method in _BODY_METHODS else None
    elif isinstance(content, bytes):
        body = content
    else:
        body, stream_body = None, content
    headers = request.headers
    if not isinstance(headers, Headers):
        raise TypeError("Request.headers must be a stario Headers object.")
    if host is not None:
        authority = host.strip().encode("latin-1")
        headers = headers.copy()
        headers.remove("host")
    length = None if stream_body is None else declared_length(request, stream_body)
    stream = conn.submit(
        request.method.encode("latin-1"),
        scheme,
        authority,
        target,
        headers,
        body,
        stream_body is not None,
        host is not None,
        length is not None,
    )
    if stream_body is not None and length is not None:
        return stream, Declared(stream_body, length)
    return stream, stream_body


async def send_h2_body(
    stream: H2Stream,
    body: AsyncIterable[bytes],
    deadline: float | None,
    idle: float | None,
    within: Within = within,
) -> None:
    """Send an async body as DATA frames, waiting while too much is unsent.

    Stops early when the stream failed, closed or was reset, or when the
    server answered (`answered`); a wait for room also ends at the
    response's progress, so a server that answers and stops granting window
    never hides its response.
    """
    declared = body.length if type(body) is Declared else -1
    sent = 0
    iterator = aiter(body)
    while True:
        try:
            piece = await within(anext(iterator), deadline, idle)
        except StopAsyncIteration:
            break
        if not isinstance(piece, (bytes, bytearray, memoryview)):
            raise TypeError(
                f"An async request body must yield bytes, not {type(piece).__name__}."
            )
        if answered(stream):
            return
        if declared >= 0:
            sent += len(piece)
            if sent > declared:  # never a byte past the declared length
                stream.reset()
                raise length_error(declared, sent, over=True)
        stream.send(bytes(piece))
        while (drain := stream.drain_waiter()) is not None:
            await within(shield(drain), deadline, idle)
            if answered(stream):
                return
    if declared >= 0 and sent != declared:
        stream.reset()
        raise length_error(declared, sent, over=False)
    stream.end_body()


def answered(stream: H2Stream) -> bool:
    """Whether an upload stops here: as on HTTP/1.1 (`_h1.answered`).

    A failed, closed or reset stream stops. So does a response that ended or
    a final head of 300 or more: what is queued is dropped, no END_STREAM is
    sent, and `finish` ends the stream with RST_STREAM NO_ERROR once the
    response is read (RFC 9113 section 8.1, as Go does).
    """
    if stream.closed or stream.failure is not None or stream.reset_sent:
        return True
    if stream.done or (stream.head_ready and stream.status_code >= 300):
        stream.stop_body()
        return True
    return False


async def _wait_progress(
    stream: H2Stream, deadline: float | None, idle: float | None
) -> None:
    await within(stream.wait(), deadline, idle)


class H2Body:
    """The response side of one HTTP/2 exchange: head, then body chunks."""

    __slots__ = ("stream",)

    def __init__(self, stream: H2Stream) -> None:
        self.stream = stream

    async def _wait(self, deadline: float | None, idle: float | None) -> None:
        await _wait_progress(self.stream, deadline, idle)

    def check_loop(self) -> None:
        """Raise `ForeignLoopError` unless the running loop owns the connection."""
        if get_running_loop() is not self.stream.connection.loop:
            raise foreign_loop_error()

    def _check(self) -> None:
        failure = self.stream.failure
        if failure is not None:
            raise ProtocolError(failure)

    async def head(self, deadline: float | None, idle: float | None) -> None:
        """Wait for the final response head."""
        stream = self.stream
        while not stream.head_ready:
            self._check()
            if stream.closed:
                raise ProtocolError(
                    "The stream closed before the response head arrived"
                )
            await self._wait(deadline, idle)

    async def next_chunk(
        self, deadline: float | None, idle: float | None
    ) -> bytes | None:
        stream = self.stream
        while True:
            chunk = stream.read()
            if chunk is not None:
                return chunk
            if stream.done:
                return None
            self._check()
            if stream.closed:
                raise ProtocolError(
                    "The stream closed in the middle of the response body"
                )
            await self._wait(deadline, idle)

    def _end(self, no_error: bool = False) -> None:
        """No more of this exchange is wanted: reset the stream if it is still
        open, and give what nobody read back to the connection window (also
        when the server already ended the stream).

        `no_error`: the response was read to its end; a stream still open
        then is one whose request body the server did not wait for.
        """
        self.stream.reset(no_error)

    async def finish(self, deadline: float | None) -> None:
        self._end(True)

    async def close(self, deadline: float | None, failed: bool = False) -> None:
        self._end()


freeze_code(globals())
