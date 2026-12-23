"""`AppTransport`: a Stario app as the other end of the client, in memory.

Each request gets its own in-memory connection: the client's
`ClientProtocol` on one end, the app's production `HttpProtocol` (the one
`serve()` runs) on the other. Routing, framing, compression and the request
span are all production code. A fake outside service is then just an app:

```python
async with Client(base_url="https://api.vendor.com", transport=AppTransport(fake)) as api:
    ...
```

Bytes written on one end reach the other end's protocol at once; nothing
leaves the process, so the client treats this channel as secure (as browsers
treat `localhost`). There is no backpressure between the ends.

`AppTransport(app, http2=True)` speaks HTTP/2 with prior knowledge on each
connection instead, so the app's HTTP/2 path (nghttp2's server session,
stream dispatch, flow control) runs.
"""

from __future__ import annotations

import asyncio
import socket
from collections.abc import Iterable
from typing import Any

from stario.http.client._errors import ClientError
from stario.http.client._h1 import H1Body, send_chunks, start_request
from stario.http.client._h2 import H2Body, send_h2_body, start_h2_request
from stario.http.client._models import Request, Response
from stario.http.compression import CompressionConfig
from stario.http.config import DEFAULT_GRACEFUL_SHUTDOWN_TIMEOUT, RequestPolicy
from stario.telemetry.noop import NoOpTracer
from stario_cython.client import ClientProtocol, H2Connection
from stario_cython.exchange import Connections
from stario_cython.protocol import HttpProtocol


def _validate_peer(peer: str) -> tuple[str, int] | None:
    if not isinstance(peer, str):
        raise TypeError(f"peer must be a str, not {type(peer).__name__}")
    if not peer:
        return None
    if peer != peer.strip():
        raise ValueError(
            f"peer must be an empty string or a valid IPv4/IPv6 address, got {peer!r}"
        )
    if ":" in peer:
        addr, sep, zone = peer.partition("%")
        if sep and (not zone or any(ch.isspace() for ch in zone)):
            raise ValueError(
                f"peer must be an empty string or a valid IPv4/IPv6 address, got {peer!r}"
            )
        family = socket.AF_INET6
    else:
        addr = peer
        family = socket.AF_INET
    try:
        socket.inet_pton(family, addr)
    except OSError as exc:
        raise ValueError(
            f"peer must be an empty string or a valid IPv4/IPv6 address, got {peer!r}"
        ) from exc
    return (peer, 0)


class _Pipe:
    """The shared state of one in-memory connection: closing either end closes both."""

    __slots__ = ("client", "closing", "loop", "server")

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        client: asyncio.BaseProtocol,
        server: asyncio.BaseProtocol,
    ) -> None:
        self.loop = loop
        self.client: asyncio.BaseProtocol | None = client
        self.server: asyncio.BaseProtocol | None = server
        self.closing = False

    def close(self) -> None:
        if self.closing:
            return
        self.closing = True
        client, server = self.client, self.server
        self.client = None
        self.server = None
        # Like a socket: connection_lost runs on the next loop turn, both ends.
        if client is not None:
            self.loop.call_soon(client.connection_lost, None)
        if server is not None:
            self.loop.call_soon(server.connection_lost, None)


class _End(asyncio.Transport):
    """One end of a `_Pipe`; `write` feeds the other end's protocol."""

    __slots__ = ("_peer", "_peername", "_pipe")

    def __init__(
        self,
        pipe: _Pipe,
        peer: Any,
        *,
        peername: tuple[str, int] | None = None,
    ) -> None:
        super().__init__()
        self._pipe = pipe
        self._peer = peer
        self._peername = peername

    def get_extra_info(self, name: str, default: Any = None) -> Any:
        if name == "peername" and self._peername is not None:
            return self._peername
        return default

    def write(self, data: bytes | bytearray | memoryview[Any]) -> None:
        if not self._pipe.closing and self._peer is not None:
            self._peer.data_received(bytes(data))

    def writelines(
        self, list_of_data: Iterable[bytes | bytearray | memoryview[Any]]
    ) -> None:
        for data in list_of_data:
            self.write(data)

    def close(self) -> None:
        self._pipe.close()
        self._peer = None

    def abort(self) -> None:
        self._pipe.close()
        self._peer = None

    def is_closing(self) -> bool:
        return self._pipe.closing

    def get_write_buffer_size(self) -> int:
        return 0

    def pause_reading(self) -> None:
        return None

    def resume_reading(self) -> None:
        return None

    def set_write_buffer_limits(
        self, high: int | None = None, low: int | None = None
    ) -> None:
        return None


class AppBody:
    """The response of one in-memory exchange, and the handler task it started.

    `finish` (the body was read to the end) waits for the handler, then hangs
    up; `close` hangs up first, then waits. Either way a handler still
    running at the deadline is cancelled, so no handler outlives its request.
    The reading itself comes from `H1Body` or `H2Body` (`AppH1Body`,
    `AppH2Body`).
    """

    transport: _End
    task: asyncio.Task[Any] | None
    span_id: Any
    _eager_done: bool

    def _init_app(self, transport: _End) -> None:
        self.transport = transport
        # The handler task (None when the protocol answered without a
        # handler, e.g. a 308 or 400 target).
        self.task = None
        # True when `task` completed synchronously during dispatch (so its
        # `on_handler_done` ran inline) or after we have synced its callbacks.
        self._eager_done = False
        # The server's request span; set by `TestClient`, which has the tracer.
        self.span_id = None

    def _attach_task(self, task: asyncio.Task[Any] | None, *, sync: bool) -> None:
        if self.task is None and task is not None:
            self.task = task
            self._eager_done = sync and task.done()

    @property
    def disconnected(self) -> bool:
        return self.transport.is_closing()

    def hang_up(self) -> None:
        """Close the connection now; the handler sees `c.disconnect`."""
        self.transport.close()

    async def finish(self, deadline: float | None) -> None:
        """Wait for the handler (until the deadline), then hang up.

        A handler still running at the deadline is cancelled and the
        exchange times out, as `TestClient` always did.
        """
        task = self.task
        try:
            if task is not None:
                if task.done():
                    if not self._eager_done:
                        # Let queued done-callbacks (`tasks.discard`,
                        # `on_handler_done` -> `span.end()`) finish first.
                        await asyncio.sleep(0)
                        self._eager_done = True
                else:
                    timeout = None
                    if deadline is not None:
                        timeout = max(0.0, deadline - asyncio.get_running_loop().time())
                    await asyncio.wait({task}, timeout=timeout)
                    if not task.done():
                        await self._end_task(0.0)
                        raise TimeoutError
                    self._eager_done = True
        finally:
            self.hang_up()

    async def close(self, deadline: float | None, failed: bool = False) -> None:
        """Hang up; the handler gets a grace to end, then is cancelled.

        The grace is `DEFAULT_GRACEFUL_SHUTDOWN_TIMEOUT` (cut to the deadline
        if shorter); after an error (`failed`) there is none, so the error is
        reported at once.
        """
        self.hang_up()
        grace = 0.0 if failed else DEFAULT_GRACEFUL_SHUTDOWN_TIMEOUT
        if deadline is not None:
            left = max(0.0, deadline - asyncio.get_running_loop().time())
            grace = min(grace, left)
        await self._end_task(grace)

    async def _end_task(self, grace: float) -> None:
        """Wait `grace` seconds, then cancel."""
        task = self.task
        if task is None:
            return
        if task.done():
            if not self._eager_done:
                await asyncio.sleep(0)
                self._eager_done = True
            return
        try:
            if grace > 0:
                await asyncio.wait({task}, timeout=grace)
        finally:
            # Also when this wait is itself cancelled: the handler never
            # outlives its exchange.
            if not task.done():
                task.cancel()
        if not task.done():
            # A handler that swallows the cancel gets the grace once more, then
            # this exchange ends with an error instead of waiting forever.
            await asyncio.wait({task}, timeout=DEFAULT_GRACEFUL_SHUTDOWN_TIMEOUT)
            if not task.done():
                coro = task.get_coro()
                name = getattr(coro, "__qualname__", None) or task.get_name()
                raise ClientError(
                    f"The handler {name!r} ignored cancellation and is still running.",
                    help_text="Let asyncio.CancelledError propagate out of the handler "
                    "(re-raise it after cleanup).",
                )
        self._eager_done = True
        if not task.cancelled():
            task.exception()  # retrieved, so asyncio does not log it as lost


class AppH1Body(AppBody, H1Body):
    """An in-memory HTTP/1.1 exchange."""

    def __init__(self, protocol: ClientProtocol, transport: _End) -> None:
        H1Body.__init__(self, protocol)
        self._init_app(transport)


class AppH2Body(AppBody, H2Body):
    """An in-memory HTTP/2 exchange (one stream on its own connection)."""

    def __init__(self, stream: Any, transport: _End) -> None:
        H2Body.__init__(self, stream)
        self._init_app(transport)


class AppTransport:
    """A transport whose other end is `app`, in memory, over HTTP/1.1 or HTTP/2.

    - `compression`: the server's compression policy (default `CompressionConfig()`).
    - `requests`: the server's request limits (default `RequestPolicy()`).
    - `tracer`: where the app's request spans go (default: nowhere).
    - `http2`: speak HTTP/2 (prior knowledge) instead of HTTP/1.1.
    - `peer`: optional IPv4 or IPv6 string exposed as `c.req.peer` (default `""`).

    Every request gets its own connection. Server-side timeouts are off, as
    in `TestClient`; the client's own deadlines apply.
    """

    __module__ = "stario.http.client"  # the public path: repr, tracebacks, pickle

    def __init__(
        self,
        app: Any,
        *,
        compression: CompressionConfig | None = None,
        requests: RequestPolicy | None = None,
        tracer: Any = None,
        http2: bool = False,
        peer: str = "",
    ) -> None:
        self.app = app
        self.http2 = http2
        self.peer = peer
        self._peername = _validate_peer(peer)
        self.compression = (
            compression if compression is not None else CompressionConfig()
        )
        self.requests = requests if requests is not None else RequestPolicy()
        self.tracer = tracer if tracer is not None else NoOpTracer()
        # Every server protocol this transport opened; it holds the Date line.
        self.connections = Connections()

    def _policy(self) -> dict[str, Any]:
        p = self.requests
        return {
            "max_header_bytes": p.max_header_bytes,
            "max_body_bytes": p.max_body_bytes,
            "header_timeout": p.header_timeout,
            "keep_alive_timeout": p.keep_alive_timeout,
            "body_timeout": p.body_timeout,
            "max_pipelined_requests": p.max_pipelined_requests,
            "write_timeout": p.write_timeout,
        }

    def _host(self, request: Request) -> str | None:
        """Hook: a `Host` line other than the URL's authority (None: the URL's)."""
        return None

    def _before_send(self) -> None:
        """Hook: runs right before the request head is written."""

    def _after_send(self, body: AppBody) -> None:
        """Hook: runs right after the head (and a bytes body) reached the app."""

    def _server(self, loop: asyncio.AbstractEventLoop) -> HttpProtocol:
        return HttpProtocol(
            loop,
            self.app,
            self.tracer,
            self.compression,
            self.connections,
            timeout_cleanup="off",
            **self._policy(),
        )

    async def __call__(self, request: Request) -> Response:
        if self.http2:
            return await self._call_h2(request)
        loop = asyncio.get_running_loop()
        server = self._server(loop)
        client = ClientProtocol(loop, max_header_bytes=1 << 20)
        pipe = _Pipe(loop, client, server)
        client_end = _End(pipe, server)
        server.connection_made(_End(pipe, client, peername=self._peername))
        client.connection_made(client_end)
        body = AppH1Body(client, client_end)
        try:
            self._before_send()
            # The app parses synchronously: the request span and the handler
            # task exist (or have already finished) when this returns.
            stream = start_request(client, request, host=self._host(request))
            body._attach_task(server.last_task, sync=True)
            self._after_send(body)
            if stream is not None:
                await send_chunks(
                    client, stream, request.deadline, request.stall_timeout
                )
                body._attach_task(server.last_task, sync=False)
            await body.head(request.deadline, request.stall_timeout)
            body._attach_task(server.last_task, sync=False)
        except BaseException:
            body._attach_task(server.last_task, sync=False)
            await body.close(request.deadline, failed=True)
            raise
        headers = client.headers
        assert headers is not None
        return Response(
            client.status_code,
            headers,
            request=request,
            http_version=client.http_version or "HTTP/1.1",
            body=body,
        )

    async def _call_h2(self, request: Request) -> Response:
        loop = asyncio.get_running_loop()
        server = self._server(loop)
        conn = H2Connection(loop, max_header_bytes=1 << 20)
        pipe = _Pipe(loop, conn, server)
        client_end = _End(pipe, server)
        server.connection_made(_End(pipe, conn, peername=self._peername))
        # Sends the preface and SETTINGS; the server answers at once.
        conn.connection_made(client_end)
        body: AppH2Body | None = None
        try:
            self._before_send()
            # The app parses synchronously: the request span and the handler
            # task exist (or have already finished) when this returns.
            stream, upload = start_h2_request(conn, request, host=self._host(request))
            body = AppH2Body(stream, client_end)
            body._attach_task(server.last_task, sync=True)
            self._after_send(body)
            if upload is not None:
                await send_h2_body(
                    stream, upload, request.deadline, request.stall_timeout
                )
                body._attach_task(server.last_task, sync=False)
            await body.head(request.deadline, request.stall_timeout)
            body._attach_task(server.last_task, sync=False)
        except BaseException:
            if body is not None:
                body._attach_task(server.last_task, sync=False)
                await body.close(request.deadline, failed=True)
            else:
                client_end.close()
            raise
        headers = stream.headers
        assert headers is not None
        return Response(
            stream.status_code,
            headers,
            request=request,
            http_version="HTTP/2",
            body=body,
        )

    async def aclose(self) -> None:
        """Close every connection that is still open."""
        for protocol in list(self.connections):
            transport = protocol.transport
            if transport is not None and not transport.is_closing():
                transport.close()
