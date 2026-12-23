"""One HTTP/1.1 exchange over a `ClientProtocol`, on any transport.

`start_request` writes the head (and a bytes body), `send_chunks` streams an
async body, `H1Body` waits for the response under the request's deadlines.
A socket transport and `AppTransport` share all of it; they differ only in
what `finish` and `close` do with the connection.
"""

from __future__ import annotations

from asyncio import get_running_loop, shield, wait, wait_for
from collections.abc import AsyncIterable, Awaitable, Callable
from typing import Any
from urllib.parse import urlsplit

from stario.http.client._errors import ProtocolError, foreign_loop_error
from stario.http.client._models import Request
from stario.http.client._url import shown_url
from stario.http.headers import Headers
from stario_cython.client import ClientProtocol, check_request, split_plain
from stario_cython.exchange import freeze, freeze_code

# Methods whose empty body is still announced with `Content-Length: 0`.
_BODY_METHODS = freeze(frozenset({"POST", "PUT", "PATCH", "QUERY"}))

# On a socket, a body is written at most this much at a time, each piece
# after the socket took the one before: `stall_timeout` sees the bytes move,
# and an answer that arrives meanwhile stops the upload. A bytes body up to
# LARGE_BODY goes out in one write with the head, as before.
SEND_PIECE = freeze(64 * 1024)
LARGE_BODY = freeze(256 * 1024)


class Declared:
    """An async request body with a length the caller declared in `content-length`.

    The writers send exactly `length` bytes, with no chunked framing, and
    raise `ProtocolError` (closing the connection or resetting the stream)
    when the body ends short or runs past it.
    """

    __slots__ = ("body", "length")

    def __init__(self, body: AsyncIterable[bytes], length: int) -> None:
        self.body = body
        self.length = length

    def __aiter__(self) -> Any:
        return aiter(self.body)


def declared_length(request: Request, stream: AsyncIterable[bytes]) -> int | None:
    """The `content-length` a caller set on a streamed body, checked; else None."""
    if "content-length" not in request.headers:
        return None
    return check_request(request.method.encode("latin-1"), request.headers, True)


def length_error(declared: int, sent: int, *, over: bool) -> ProtocolError:
    return ProtocolError(
        f"The request body is longer than its declared content-length ({declared}); "
        "it was stopped before sending the extra bytes."
        if over
        else f"The request body ended after {sent} bytes, short of its declared "
        f"content-length ({declared}).",
        help_text="Set content-length to the number of bytes the stream yields, "
        "or leave it out to send the body chunked.",
    )


def wire_target(url: str) -> tuple[bytes, bytes]:
    """The request-target and the Host value for `url` (ASCII, as the client built it)."""
    plain = split_plain(url)  # the common case, read in C
    if plain is not None:
        return plain[4], plain[3]
    parts = urlsplit(url)
    target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    try:
        return target.encode("ascii"), parts.netloc.encode("ascii")
    except UnicodeEncodeError:
        raise ValueError(
            f"The URL {shown_url(url)!r} is not ASCII: build requests with the client, "
            "which percent-encodes the path and IDNA-encodes the host."
        ) from None


class _SingleChunk:
    """One bytes body yielded once, clearing its reference on first read."""

    __slots__ = ("_data",)

    def __init__(self, data: bytes) -> None:
        self._data: bytes | None = data

    def __aiter__(self) -> _SingleChunk:
        return self

    async def __anext__(self) -> bytes:
        data = self._data
        if data is None:
            raise StopAsyncIteration
        self._data = None
        return data


def start_request(
    protocol: ClientProtocol,
    request: Request,
    *,
    host: str | None = None,
    proxy_authorization: bytes | None = None,
    absolute: bool = False,
    pieces: bool = False,
    target: bytes | None = None,
    authority: bytes | None = None,
) -> AsyncIterable[bytes] | None:
    """Write the head and a bytes body; return an async body still to send.

    `host` replaces the URL's authority in the `Host` line; only `TestClient`
    passes one (a test's own `host` header). `absolute` writes the target in
    absolute form, for a request to an HTTP proxy, with `proxy_authorization`
    (if any) as that hop's `Proxy-Authorization`; the request's own headers
    are not changed. `pieces` (a socket): a bytes body over `LARGE_BODY` is
    returned to be sent by `send_chunks` in pieces, with its length in the
    head.
    """
    if target is None or authority is None:
        target, authority = wire_target(request.url)
    if absolute:
        # The fragment is the caller's (RFC 9110 4.2.4): never on the wire.
        head = request.url.partition("#")[0]
        scheme, sep, rest = head.partition("://")
        raw_target = f"{scheme.lower()}{sep}{rest}" if sep else head
        target = raw_target.encode("ascii")
    content = request.content
    stream: AsyncIterable[bytes] | None = None
    body: bytes | None
    if content is None:
        body = b"" if request.method in _BODY_METHODS else None
    elif isinstance(content, bytes):
        body = content
    else:
        body, stream = None, content
    sized = None
    if pieces and body is not None and len(body) > LARGE_BODY:
        sized, body = body, None
    headers = request.headers
    if not isinstance(headers, Headers):
        raise TypeError("Request.headers must be a stario Headers object.")
    if host is not None:
        authority = host.strip().encode("latin-1")
        headers = headers.copy()
        headers.remove("host")
    if proxy_authorization is not None:
        if headers is request.headers:
            headers = headers.copy()
        headers.remove("proxy-authorization")
        headers.unsafe_add(b"proxy-authorization", proxy_authorization)
    if sized is not None:
        if headers is request.headers:
            headers = headers.copy()
        headers.unsafe_add(b"content-length", b"%d" % len(sized))
        stream = Declared(_SingleChunk(sized), len(sized))
        length = len(sized)
    else:
        length = None if stream is None else declared_length(request, stream)
    protocol.send_request(
        request.method.encode("latin-1"),
        target,
        authority,
        headers,
        body,
        stream is not None,
        request.method == "HEAD",
        host is not None,
        absolute,
        length is not None,
    )
    if sized is not None:
        return stream
    if stream is not None and length is not None:
        return Declared(stream, length)
    return stream


def _timeout_for(
    deadline: float | None, idle: float | None
) -> tuple[float | None, bool]:
    """Seconds to wait, and whether the idle limit is the nearer one."""
    timeout = None
    if deadline is not None:
        timeout = deadline - get_running_loop().time()
        if timeout <= 0:
            raise TimeoutError
    if idle is not None and (timeout is None or idle < timeout):
        return idle, True
    return timeout, False


async def within(
    awaitable: Awaitable[Any], deadline: float | None, idle: float | None
) -> Any:
    timeout, is_idle = _timeout_for(deadline, idle)
    if timeout is None:
        return await awaitable
    try:
        return await wait_for(awaitable, timeout)
    except TimeoutError:
        if is_idle:
            raise TimeoutError(
                f"No bytes moved for {idle}s (stall_timeout); the exchange was ended."
            ) from None
        raise TimeoutError from None


type Within = Callable[[Awaitable[Any], float | None, float | None], Awaitable[Any]]


def answered(protocol: ClientProtocol) -> bool:
    """Whether an upload stops here, because of what came back so far.

    It stops when the exchange failed or the connection closed (closed now),
    when the response ended, or at a final head of 300 or more (Go's rule:
    the server does not want the rest). Either way the connection carries
    no other request; it closes once the response is read. A 1xx or 2xx head
    lets the upload go on: the server may still read it (full duplex).
    """
    if protocol.failure is not None or protocol.closed:
        protocol.close()
        return True
    if protocol.done or (protocol.head_ready and protocol.status_code >= 300):
        protocol.no_reuse()
        return True
    return False


async def send_chunks(
    protocol: ClientProtocol,
    stream: AsyncIterable[bytes],
    deadline: float | None,
    idle: float | None,
    within: Within = within,
    piece_size: int = 0,
) -> None:
    """Send an async body chunked, under the exchange deadline and the idle limit.

    Stops early when the server answered (`answered`): a wait for the socket
    also ends at the response's progress, so a server that answers and
    stops reading never hides its response. `within` waits under the
    deadlines (the network transport's waits on the tick). `piece_size`
    (a socket: `SEND_PIECE`) cuts a larger piece, each part written once
    the socket took the one before.
    """
    declared = stream.length if type(stream) is Declared else -1
    sent = 0
    iterator = aiter(stream)
    while True:
        try:
            piece = await within(anext(iterator), deadline, idle)
        except StopAsyncIteration:
            break
        if not isinstance(piece, (bytes, bytearray, memoryview)):
            raise TypeError(
                f"An async request body must yield bytes, not {type(piece).__name__}."
            )
        if answered(protocol):
            return
        if declared >= 0:
            sent += len(piece)
            if sent > declared:  # never a byte past the declared length
                protocol.close()
                raise length_error(declared, sent, over=True)
        if piece_size and len(piece) > piece_size:
            view = memoryview(piece).cast("B")
            for start in range(0, len(view), piece_size):
                if start and answered(protocol):
                    return
                if not await _room(protocol, deadline, idle, within):
                    return
                _send(protocol, bytes(view[start : start + piece_size]), declared)
            continue
        if not await _room(protocol, deadline, idle, within):
            return
        _send(protocol, bytes(piece), declared)
    if declared >= 0:
        if sent != declared:
            protocol.close()
            raise length_error(declared, sent, over=False)
        return
    protocol.end_chunks()


async def _room(
    protocol: ClientProtocol, deadline: float | None, idle: float | None, within: Within
) -> bool:
    """Wait until the socket takes more; False when the upload stops instead."""
    while (drain := protocol.drain_waiter()) is not None:
        await within(shield(drain), deadline, idle)
        if answered(protocol):
            return False
    return True


def _send(protocol: ClientProtocol, data: bytes, declared: int) -> None:
    if declared >= 0:
        protocol.send_body(data)
    else:
        protocol.send_chunk(data)
    if protocol.deadline is not None:
        protocol.deadline.progress()


async def wait_progress(
    protocol: ClientProtocol, deadline: float | None, idle: float | None
) -> None:
    """Wait for the protocol's next progress; `TimeoutError` past a deadline."""
    future = protocol.wait()
    timeout = None
    if deadline is not None:
        timeout = deadline - get_running_loop().time()
        if timeout <= 0:
            raise TimeoutError
    if idle is not None and (timeout is None or idle < timeout):
        done, _ = await wait((future,), timeout=idle)
        if not done:
            raise TimeoutError(
                f"No bytes moved for {idle}s (stall_timeout); the exchange was ended."
            )
        return
    if timeout is None:
        await future
        return
    done, _ = await wait((future,), timeout=timeout)
    if not done:
        raise TimeoutError


class H1Body:
    """The response side of one exchange: head, then body chunks."""

    __slots__ = ("protocol",)

    def __init__(self, protocol: ClientProtocol) -> None:
        self.protocol = protocol

    async def _wait(self, deadline: float | None, idle: float | None) -> None:
        await wait_progress(self.protocol, deadline, idle)

    def check_loop(self) -> None:
        """Raise `ForeignLoopError` unless the running loop owns the connection."""
        if get_running_loop() is not self.protocol.loop:
            raise foreign_loop_error()

    def _check(self) -> None:
        protocol = self.protocol
        if protocol.failure is not None:
            raise ProtocolError(protocol.failure)

    async def head(self, deadline: float | None, idle: float | None) -> None:
        """Wait for the final response head."""
        protocol = self.protocol
        while not protocol.head_ready:
            self._check()
            if protocol.closed:
                raise ProtocolError(
                    "The connection closed before the response head arrived"
                )
            await self._wait(deadline, idle)

    async def next_chunk(
        self, deadline: float | None, idle: float | None
    ) -> bytes | None:
        protocol = self.protocol
        while True:
            chunk = protocol.read()
            if chunk is not None:
                return chunk
            self._check()
            if protocol.done:
                return None
            if protocol.closed:
                raise ProtocolError(
                    "The connection closed in the middle of the response body"
                )
            await self._wait(deadline, idle)

    async def finish(self, deadline: float | None) -> None:
        if not self.protocol.reusable:
            self.protocol.close()

    async def close(self, deadline: float | None, failed: bool = False) -> None:
        self.protocol.close()


freeze_code(globals())
