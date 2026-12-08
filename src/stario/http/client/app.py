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
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from typing import Any

from stario.http.client.errors import ClientError
from stario.http.client.h1 import H1Body, send_chunks, start_request
from stario.http.client.models import Request, Response
from stario.http.compression import CompressionConfig
from stario.http.config import DEFAULT_GRACEFUL_SHUTDOWN_TIMEOUT, RequestPolicy
from stario.telemetry.noop import NoOpTracer
from stario_cython.client import ClientProtocol
from stario_cython.protocol import Connections, HttpProtocol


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
        self.client = client
        self.server = server
        self.closing = False

    def close(self) -> None:
        if self.closing:
            return
        self.closing = True
        # Like a socket: connection_lost runs on the next loop turn, both ends.
        self.loop.call_soon(self.client.connection_lost, None)
        self.loop.call_soon(self.server.connection_lost, None)


class _End(asyncio.Transport):
    """One end of a `_Pipe`; `write` feeds the other end's protocol."""

    __slots__ = ("_peer", "_pipe")

    def __init__(self, pipe: _Pipe, peer: Any) -> None:
        super().__init__()
        self._pipe = pipe
        self._peer = peer

    def write(self, data: bytes | bytearray | memoryview[Any]) -> None:
        if not self._pipe.closing:
            self._peer.data_received(bytes(data))

    def writelines(
        self, list_of_data: Iterable[bytes | bytearray | memoryview[Any]]
    ) -> None:
        for data in list_of_data:
            self.write(data)

    def close(self) -> None:
        self._pipe.close()

    def abort(self) -> None:
        self._pipe.close()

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


class AppBody(H1Body):
    """The response of one in-memory exchange, and the handler task it started.

    `finish` (the body was read to the end) waits for the handler, then hangs
    up; `close` hangs up first, then waits. Either way a handler still
    running at the deadline is cancelled, so no handler outlives its request.
    """

    __slots__ = ("span_id", "task", "transport")

    def __init__(self, protocol: ClientProtocol, transport: _End) -> None:
        super().__init__(protocol)
        self.transport = transport
        # The handler task (None when the protocol answered without a
        # handler, e.g. a 308 or 400 target).
        self.task: asyncio.Task[Any] | None = None
        # The server's request span; set by `TestClient`, which has the tracer.
        self.span_id: Any = None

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
            if task is not None and not task.done():
                timeout = None
                if deadline is not None:
                    timeout = max(0.0, deadline - asyncio.get_running_loop().time())
                await asyncio.wait({task}, timeout=timeout)
                if not task.done():
                    await self._end_task(0.0)
                    raise TimeoutError
        finally:
            self.hang_up()

    async def close(self, deadline: float | None, failed: bool = False) -> None:
        """Hang up; the handler gets a short grace to end, then is cancelled.

        The grace is the server's graceful shutdown time, cut to the
        deadline; after an error (`failed`) there is none, so the error is
        reported at once.
        """
        self.hang_up()
        grace = 0.0 if failed else DEFAULT_GRACEFUL_SHUTDOWN_TIMEOUT
        if deadline is not None:
            grace = min(grace, max(0.0, deadline - asyncio.get_running_loop().time()))
        await self._end_task(grace)

    async def _end_task(self, grace: float) -> None:
        task = self.task
        if task is None or task.done():
            return
        try:
            if grace > 0:
                await asyncio.wait({task}, timeout=grace)
        finally:
            # Also when this wait is itself cancelled: the handler never
            # outlives its exchange.
            if not task.done():
                task.cancel()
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
        if not task.cancelled():
            task.exception()  # retrieved, so asyncio does not log it as lost


class AppTransport:
    """A transport whose other end is `app`, in memory, over HTTP/1.1.

    - `compression`: the server's compression policy (default `CompressionConfig()`).
    - `requests`: the server's request limits (default `RequestPolicy()`).
    - `tracer`: where the app's request spans go (default: nowhere).

    Server-side timeouts are off, as in `TestClient`; the client's own
    deadlines apply.
    """

    def __init__(
        self,
        app: Any,
        *,
        compression: CompressionConfig | None = None,
        requests: RequestPolicy | None = None,
        tracer: Any = None,
    ) -> None:
        self.app = app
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

    async def __call__(self, request: Request) -> Response:
        loop = asyncio.get_running_loop()
        server = HttpProtocol(
            loop,
            self.app,
            self.tracer,
            self.compression,
            self.connections,
            timeout_cleanup="off",
            **self._policy(),
        )
        client = ClientProtocol(loop)
        pipe = _Pipe(loop, client, server)
        client_end = _End(pipe, server)
        server.connection_made(_End(pipe, client))
        client.connection_made(client_end)
        body = AppBody(client, client_end)
        try:
            self._before_send()
            # The app parses synchronously: the request span and the handler
            # task exist (or have already finished) when this returns.
            stream = start_request(client, request, host=self._host(request))
            body.task = server.last_task
            self._after_send(body)
            if stream is not None:
                await send_chunks(
                    client, stream, request.deadline, request.idle_timeout
                )
            await body.head(request.deadline, request.idle_timeout)
        except BaseException:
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

    async def aclose(self) -> None:
        """Close every connection that is still open."""
        for protocol in list(self.connections):
            transport = protocol.transport
            if transport is not None and not transport.is_closing():
                transport.close()
