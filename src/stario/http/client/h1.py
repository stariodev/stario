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

from stario.http.client.errors import ProtocolError, foreign_loop_error
from stario.http.client.models import Request
from stario.http.headers import Headers
from stario_cython.client import ClientProtocol, freeze, freeze_code, split_plain

# Methods whose empty body is still announced with `Content-Length: 0`.
_BODY_METHODS = freeze(frozenset({"POST", "PUT", "PATCH", "QUERY"}))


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
            f"The URL {_shown(url)!r} is not ASCII: build requests with the client, "
            "which percent-encodes the path and IDNA-encodes the host."
        ) from None


def _shown(url: str) -> str:
    from stario.http.client.client import shown_url

    return shown_url(url)


def start_request(
    protocol: ClientProtocol,
    request: Request,
    *,
    host: str | None = None,
    proxy_authorization: bytes | None = None,
    absolute: bool = False,
) -> AsyncIterable[bytes] | None:
    """Write the head and a bytes body; return an async body still to send.

    `host` replaces the URL's authority in the `Host` line; only `TestClient`
    passes one (a test's own `host` header). `absolute` writes the target in
    absolute form, for a request to an HTTP proxy, with `proxy_authorization`
    (if any) as that hop's `Proxy-Authorization`; the request's own headers
    are not changed.
    """
    target, authority = wire_target(request.url)
    if absolute:
        target = request.url.encode("ascii")
    content = request.content
    stream: AsyncIterable[bytes] | None = None
    body: bytes | None
    if content is None:
        body = b"" if request.method in _BODY_METHODS else None
    elif isinstance(content, bytes):
        body = content
    else:
        body, stream = None, content
    headers = request.headers
    if not isinstance(headers, Headers):
        raise TypeError("Request.headers must be a stario Headers object.")
    if host is not None:
        authority = host.strip().encode("latin-1")
        headers = Headers()
        for name, value in request.headers.unsafe_items():
            if name != b"host":
                headers.unsafe_add(name, value)
    if proxy_authorization is not None:
        headers = Headers()
        for name, value in request.headers.unsafe_items():
            if name != b"proxy-authorization":
                headers.unsafe_add(name, value)
        headers.unsafe_add(b"proxy-authorization", proxy_authorization)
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
    )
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


async def _within[T](
    awaitable: Awaitable[T], deadline: float | None, idle: float | None
) -> T:
    timeout, is_idle = _timeout_for(deadline, idle)
    if timeout is None:
        return await awaitable
    try:
        return await wait_for(awaitable, timeout)
    except TimeoutError:
        if is_idle:
            raise TimeoutError(
                f"No bytes moved for {idle}s (idle_timeout); the exchange was ended."
            ) from None
        raise TimeoutError from None


type Within = Callable[[Awaitable[Any], float | None, float | None], Awaitable[Any]]


async def send_chunks(
    protocol: ClientProtocol,
    stream: AsyncIterable[bytes],
    deadline: float | None,
    idle: float | None,
    within: Within = _within,
) -> None:
    """Send an async body chunked, under the exchange deadline and the idle limit.

    Stops early when the response failed, closed or already ended. `within`
    waits under the deadlines (the network transport's waits on the tick).
    """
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
        if protocol.failure is not None or protocol.closed or protocol.done:
            # The server answered (or failed) before the body ended: the
            # connection is out of step and cannot carry another request.
            protocol.close()
            return
        if (drain := protocol.drain_waiter()) is not None:
            await within(shield(drain), deadline, idle)
        protocol.send_chunk(bytes(piece))
        if protocol.deadline is not None:
            protocol.deadline.progress()
    protocol.end_chunks()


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
                f"No bytes arrived for {idle}s (idle_timeout); the exchange was ended."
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
