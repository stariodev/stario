"""The transport contract, and the network transport.

A transport is a `Send`: request in, response out (at the headers). Go's
rule holds: it never interprets a response (no redirects, no cookies, no
status checks), and it raises only when there is no response. Client
middleware turns a `Send` into a `Send`, as server middleware wraps a
handler.

`Transport` opens real connections: TCP and TLS over asyncio. Over TLS the
server picks HTTP/2 or HTTP/1.1 by ALPN; `http://` is HTTP/1.1 unless
`cleartext_http2=True`. HTTP/2 carries every request to an origin on one
connection per event loop; HTTP/1.1 has a pool per event loop (one request
per connection, no pipelining). Its state on a loop is stored on the loop
object, one attribute per transport (design, section 7); every deadline is
a field on the loop's `Connections` tick.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import itertools
import os
import re
import ssl
import threading
import warnings
from collections.abc import Awaitable, Callable
from contextlib import suppress
from functools import partial
from typing import Any
from urllib.parse import urlsplit

from stario.http.client.dial import ALPN as BY_ALPN
from stario.http.client.dial import H1_ONLY, PRIOR, Route
from stario.http.client.errors import ConnectError, ProtocolError
from stario.http.client.h1 import H1Body, send_chunks, start_request
from stario.http.client.h2 import H2Body, send_h2_body, start_h2_request
from stario.http.client.models import Request, Response
from stario.http.client.pool import Key, LoopState, timeout_error, waiting
from stario.http.client.proxy import ProxyRules
from stario_cython.client import (
    DEFAULT_MAX_HEADER_BYTES,
    ClientProtocol,
    Deadline,
    H2Connection,
    H2Stream,
)

type Send = Callable[[Request], Awaitable[Response]]
type ClientMiddleware = Callable[[Send], Send]

ACCEPT_ENCODING = "zstd, br, gzip"
DEFAULT_CONNECT_TIMEOUT = 10.0
DEFAULT_IDLE_CONNECTION_TIMEOUT = 90.0
DEFAULT_PING = 15.0

# Methods that change nothing on the server; with an `Idempotency-Key`
# header any method counts. Retried once on a reused connection that failed
# before any response byte (Go's rule).
_IDEMPOTENT = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})
_DEFAULT_PORTS = {"http": 80, "https": 443}
_ids = itertools.count(1)
_ids_lock = threading.Lock()
# A host as it goes on the wire: a DNS name (ASCII, after IDNA), an IPv4
# address, or an IPv6 address (with an optional zone).
_HOST = re.compile(r"[A-Za-z0-9._-]+|[0-9A-Fa-f:.]+(%[A-Za-z0-9._~-]+)?")
_CONTROL = re.compile(r"[\x00-\x20\x7f]")
# The ALPN protocols this client speaks, in the order it prefers them.
ALPN = ("h2", "http/1.1")
# Waiting for other loops to close their connections at `aclose`.
_CLOSE_WAIT = 5.0


def tls_context(
    *,
    cafile: str | os.PathLike[str] | None = None,
    capath: str | os.PathLike[str] | None = None,
    cadata: str | bytes | None = None,
    http2: bool = True,
) -> ssl.SSLContext:
    """The client's TLS context: start here for a private CA or a client certificate.

    The system trust store (or `cafile` / `capath` / `cadata` instead), TLS
    1.2 or newer, certificates and host names checked, and the ALPN list
    this client speaks (`h2`, then `http/1.1`; only `http/1.1` with
    `http2=False`, for `Transport(http2=False)`). Add a client certificate
    with `context.load_cert_chain(...)`, then pass it as
    `Transport(tls=context)`.
    """
    return _context(
        ALPN if http2 else ALPN[1:], cafile=cafile, capath=capath, cadata=cadata
    )


def _context(alpn: tuple[str, ...], **trust: Any) -> ssl.SSLContext:
    context = ssl.create_default_context(**trust)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.set_alpn_protocols(list(alpn))
    return context


default_tls_context = tls_context


def _check_tls(context: Any) -> ssl.SSLContext:
    if not isinstance(context, ssl.SSLContext):
        raise TypeError(
            "tls= takes an ssl.SSLContext (start from stario.http.client.tls_context(...)); "
            "there is no 'do not verify' flag."
        )
    if context.protocol == ssl.PROTOCOL_TLS_SERVER:
        raise ValueError(
            "tls= got a server-side SSLContext; use a client context from "
            "stario.http.client.tls_context(...)."
        )
    floor = context.minimum_version
    if floor in (ssl.TLSVersion.MINIMUM_SUPPORTED,) or (
        floor != ssl.TLSVersion.MAXIMUM_SUPPORTED and floor < ssl.TLSVersion.TLSv1_2
    ):
        raise ValueError(
            f"tls= allows {floor.name}, below the TLS 1.2 floor; set "
            "context.minimum_version = ssl.TLSVersion.TLSv1_2, or start from "
            "stario.http.client.tls_context(...)."
        )
    return context


def _wire_url(url: str) -> str:
    """`url` with its host checked and IDNA-encoded, by the client's own rules."""
    from stario.http.client.client import absolute_url

    return absolute_url(url)


class H2NetBody(H2Body):
    """The response side of one HTTP/2 exchange on the network.

    Ending it early resets the stream; the connection stays. A body
    collected before it was finished or closed resets its stream (and takes
    its deadline off the tick) and warns.
    """

    __slots__ = ("deadline", "ended", "state")

    def __init__(self, stream: H2Stream, state: LoopState, deadline: Deadline) -> None:
        super().__init__(stream)
        self.state = state
        self.deadline = deadline
        self.ended = False

    async def _wait(self, deadline: float | None, idle: float | None) -> None:
        await waiting(self.deadline, self.stream.wait())

    async def next_chunk(
        self, deadline: float | None, idle: float | None
    ) -> bytes | None:
        if self.deadline.fired:
            raise timeout_error(self.deadline, ended=True)
        self.deadline.unread_after = 0.0  # someone reads: the caller's to finish
        return await super().next_chunk(deadline, idle)

    def _done(self) -> None:
        self.ended = True
        self.deadline.unread_after = 0.0
        self.state.unwatch(self.deadline)
        self.stream.deadline = None

    def __del__(self) -> None:
        if self.ended:
            return
        self.ended = True
        warnings.warn(
            "A response was collected before it was read to the end or closed; "
            "its HTTP/2 stream was reset. Read it (`await response.body()`), use "
            "`async with client.stream(...)`, or call `await response.aclose()`.",
            ResourceWarning,
            stacklevel=1,
        )
        state, stream, deadline = self.state, self.stream, self.deadline
        loop = state.loop
        if asyncio._get_running_loop() is loop:
            state.expire_stream(stream, deadline)
        elif not loop.is_closed():
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(state.expire_stream, stream, deadline)

    async def finish(self, deadline: float | None) -> None:
        self._done()
        self._end()

    async def close(self, deadline: float | None, failed: bool = False) -> None:
        self._done()
        self._end()


class NetBody(H1Body):
    """The response side of one network exchange; the connection goes back to the pool.

    A body collected before it was finished or closed closes its connection
    (freeing its pool slot and taking its deadline off the tick) and warns.
    """

    __slots__ = ("deadline", "ended", "state")

    def __init__(
        self, protocol: ClientProtocol, state: LoopState, deadline: Deadline
    ) -> None:
        super().__init__(protocol)
        self.state = state
        self.deadline = deadline
        self.ended = False

    async def _wait(self, deadline: float | None, idle: float | None) -> None:
        await waiting(self.deadline, self.protocol.wait())

    async def next_chunk(
        self, deadline: float | None, idle: float | None
    ) -> bytes | None:
        if self.deadline.fired:
            # The tick ended this response (its deadline passed while nobody
            # read): say so, not "the connection closed".
            raise timeout_error(self.deadline, ended=True)
        return await super().next_chunk(deadline, idle)

    def _done(self) -> None:
        self.ended = True
        self.protocol.unread = False
        self.state.unwatch(self.deadline)
        self.protocol.deadline = None

    def __del__(self) -> None:
        if self.ended:
            return
        self.ended = True
        warnings.warn(
            "A response was collected before it was read to the end or closed; "
            "its connection was closed. Read it (`await response.body()`), use "
            "`async with client.stream(...)`, or call `await response.aclose()`.",
            ResourceWarning,
            stacklevel=1,
        )
        state, protocol, deadline = self.state, self.protocol, self.deadline
        loop = state.loop
        if asyncio._get_running_loop() is loop:
            state.expire(protocol, deadline)
        elif not loop.is_closed():
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(state.expire, protocol, deadline)

    async def finish(self, deadline: float | None) -> None:
        self._done()
        self.state.release(self.protocol)

    async def close(self, deadline: float | None, failed: bool = False) -> None:
        """The caller stopped: a response read to the end still goes back to the pool."""
        self._done()
        if not failed and self.protocol.reusable:
            self.state.release(self.protocol)
        else:
            self.protocol.close()


class Transport:
    """Connections to the network: TCP, TLS and HTTP/1.1, pooled per event loop.

    - `tls`: the TLS settings. Default: the system trust store, TLS 1.2 or
      newer, host names checked, SNI sent (`tls_context()`). An
      `ssl.SSLContext` replaces it and is used exactly as given; one that
      allows less than TLS 1.2, or is made for servers, is refused. There is
      no flag that turns checking off: that takes a context that says so.
    - `http2`: True (default) offers `h2` then `http/1.1` by ALPN over TLS
      and speaks what the server picks; False forces HTTP/1.1 (the default
      context then offers only `http/1.1`). A caller's own context is never
      changed: whatever its ALPN picks that this transport speaks is used,
      and no ALPN at all means HTTP/1.1.
    - `cleartext_http2`: `http://` origins use HTTP/2 with prior knowledge,
      with no fallback (not through an HTTP proxy, which speaks HTTP/1.1).
    - `connect_timeout`: DNS, TCP and TLS (and a proxy's CONNECT) together.
    - `idle_connection_timeout`: an unused connection closes after this.
    - `max_connections_per_host`: none by default. When set, counted per
      event loop, and a request over it waits for a free connection.
    - `proxy`: an `http://` proxy URL for every request; by default
      `HTTPS_PROXY`, `HTTP_PROXY` and `NO_PROXY` (read once, here), unless
      `trust_env=False`.
    - `max_header_bytes`: a larger response head fails (on HTTP/2, counted
      as HPACK decodes it, 32 bytes per field on top).
    - `ping_after`, `ping_timeout`: an HTTP/2 connection with open streams
      that heard nothing for `ping_after` is pinged; no answer within
      `ping_timeout` closes it and fails its streams. None turns pings off.

    Settings are frozen when the transport is built. One transport may be
    shared by several clients (`Client(transport=...)`, `client.derive`);
    each event loop that calls it gets its own connections.
    """

    def __init__(
        self,
        *,
        tls: ssl.SSLContext | None = None,
        http2: bool = True,
        cleartext_http2: bool = False,
        connect_timeout: float | None = DEFAULT_CONNECT_TIMEOUT,
        idle_connection_timeout: float | None = DEFAULT_IDLE_CONNECTION_TIMEOUT,
        ping_after: float | None = DEFAULT_PING,
        ping_timeout: float | None = DEFAULT_PING,
        max_connections_per_host: int | None = None,
        proxy: str | None = None,
        trust_env: bool = True,
        max_header_bytes: int = DEFAULT_MAX_HEADER_BYTES,
    ) -> None:
        if tls is not None:
            _check_tls(tls)
            if tls.verify_mode == ssl.CERT_NONE or not tls.check_hostname:
                warnings.warn(
                    "This Transport's SSLContext does not check "
                    + (
                        "certificates"
                        if tls.verify_mode == ssl.CERT_NONE
                        else "host names"
                    )
                    + ": anyone on the path can read and change its traffic. Start "
                    "from stario.http.client.tls_context(...) to keep checking on.",
                    UserWarning,
                    stacklevel=2,
                )
        if max_connections_per_host is not None and max_connections_per_host < 1:
            raise ValueError("max_connections_per_host must be at least 1, or None.")
        if max_header_bytes < 1024:
            raise ValueError("max_header_bytes must be at least 1024.")
        # A caller's context is used exactly as given, never changed.
        self.tls = tls if tls is not None else _context(ALPN if http2 else ALPN[1:])
        self.http2 = http2
        self.cleartext_http2 = cleartext_http2
        self.connect_timeout = connect_timeout
        self.idle_connection_timeout = idle_connection_timeout
        self.ping_after = ping_after
        self.ping_timeout = ping_timeout
        self.max_connections_per_host = max_connections_per_host
        self.trust_env = trust_env
        self.max_header_bytes = max_header_bytes
        self.proxy = ProxyRules(proxy, trust_env, os.environ)
        self._closed = False
        with _ids_lock:
            self._slot = f"_stario_client_{next(_ids)}"
        # Cold path only (close and repr): loop -> state.
        self._states: dict[asyncio.AbstractEventLoop, LoopState] = {}
        self._states_lock = threading.Lock()

    # -- per-loop state -------------------------------------------------------

    def _state(self, _running: Any = asyncio.get_running_loop) -> LoopState:
        loop = _running()
        try:
            return getattr(loop, self._slot)
        except AttributeError:
            return self._open_state(loop)

    def _open_state(self, loop: asyncio.AbstractEventLoop) -> LoopState:
        state = self._states.get(loop)  # a loop that refuses attributes
        if state is not None and not state.closed:
            return state
        if self._closed:
            raise _closed_error()
        state = LoopState(
            loop,
            limit=self.max_connections_per_host,
            connect_timeout=self.connect_timeout,
            idle_connection_timeout=self.idle_connection_timeout,
            max_header_bytes=self.max_header_bytes,
            forget=self._forget,
            ping_after=self.ping_after,
            ping_timeout=self.ping_timeout,
        )
        with self._states_lock:
            self._states[loop] = state
        with suppress(AttributeError):  # else found through `_states`
            setattr(loop, self._slot, state)
        return state

    def _forget(self, loop: asyncio.AbstractEventLoop) -> None:
        """A loop's state closed: drop it, so a later call on that loop starts afresh."""
        with self._states_lock:
            self._states.pop(loop, None)
        with suppress(AttributeError):
            delattr(loop, self._slot)

    def _route(self, state: LoopState, key: Key) -> Route:
        route = state.routes.get(key)
        if route is None:
            scheme, host, port = key
            try:
                proxy = self.proxy.for_origin(scheme, host, port)
            except ValueError as exc:
                raise ConnectError(
                    str(exc),
                    help_text="Fix HTTPS_PROXY / HTTP_PROXY, pass proxy=, or "
                    "trust_env=False to ignore the environment.",
                ) from None
            if not self.http2:
                mode = H1_ONLY
            elif scheme == "https":
                mode = BY_ALPN
            else:
                mode = PRIOR if self.cleartext_http2 and proxy is None else H1_ONLY
            route = Route(
                scheme, host, port, proxy, self.tls if scheme == "https" else None, mode
            )
            state.routes[key] = route
        return route

    # -- one request ----------------------------------------------------------

    async def __call__(self, request: Request) -> Response:
        if self._closed:
            raise _closed_error()
        if _CONTROL.search(request.url):
            # urlsplit would drop tabs and line breaks without a word.
            raise ValueError(
                f"The URL {request.url!r} holds a space or a control character; "
                "percent-encode it."
            )
        state = self._state()
        parts = urlsplit(request.url)
        scheme = parts.scheme
        host = parts.hostname or ""
        if scheme not in _DEFAULT_PORTS or not host:
            raise ValueError(f"{request.url!r} is not an absolute http(s) URL.")
        if not _HOST.fullmatch(host) or "@" in parts.netloc:
            # Not a plain host (or credentials): the client's rules decide,
            # also for a Request built by hand and sent with `send()`.
            request.url = _wire_url(request.url)
            parts = urlsplit(request.url)
            host = parts.hostname or ""
            if not _HOST.fullmatch(host):
                raise ValueError(
                    f"Invalid host {host!r} in {request.url!r}: use a DNS name, "
                    "an IP address, or the xn-- form of an international name."
                )
        port = parts.port
        if port == 0:
            raise ValueError(
                f"The URL {request.url!r} names port 0; no server listens there."
            )
        key: Key = (scheme, host, port or _DEFAULT_PORTS[scheme])
        route = self._route(state, key)
        request.headers.setdefault("accept-encoding", ACCEPT_ENCODING)
        span = request.span
        deadline = Deadline(
            request.deadline or 0.0,
            request.idle_timeout or 0.0,
            state.loop,
        )
        state.watch(deadline)
        try:
            return await self._exchange(state, key, route, request, deadline, span)
        except BaseException:
            state.unwatch(deadline)
            raise

    async def _exchange(
        self,
        state: LoopState,
        key: Key,
        route: Route,
        request: Request,
        deadline: Deadline,
        span: Any,
    ) -> Response:
        replayable = request.content is None or isinstance(request.content, bytes)
        retry_allowed = replayable and (
            request.method in _IDEMPOTENT or "idempotency-key" in request.headers
        )
        proxy_authorization = (
            route.proxy.authorization
            if route.absolute_form and route.proxy is not None
            else None
        )
        attempt = 0
        while True:
            attempt += 1
            protocol, reused = await state.acquire(key, route, deadline, span)
            if reused and span is not None:
                span.event("client.connection_reused")
            if isinstance(protocol, H2Connection):
                try:
                    return await self._exchange_h2(
                        state, protocol, request, deadline, span
                    )
                except _StreamFailed as exc:
                    if (
                        attempt == 1
                        and replayable
                        and not deadline.fired
                        and (
                            exc.unprocessed
                            or (reused and retry_allowed and exc.nothing_received)
                        )
                    ):
                        continue  # the server did not process it: once more
                    raise ProtocolError(str(exc)) from None
            protocol.deadline = deadline
            body: NetBody | None = None
            try:
                try:
                    stream = start_request(
                        protocol,
                        request,
                        proxy_authorization=proxy_authorization,
                        absolute=route.absolute_form,
                    )
                except RuntimeError as exc:  # closed under us: nothing was sent
                    raise ProtocolError(str(exc)) from None
                body = NetBody(protocol, state, deadline)
                if stream is not None:
                    await send_chunks(
                        protocol,
                        stream,
                        None,
                        None,
                        lambda aw, _d, _i: waiting(deadline, aw),
                    )
                await body.head(None, None)
            except ProtocolError:
                if body is not None:
                    body.ended = True
                protocol.deadline = None
                protocol.close()
                if (
                    attempt == 1
                    and reused
                    and retry_allowed
                    and not protocol.received
                    and not deadline.fired
                ):
                    continue  # the server closed the idle connection: once more
                raise
            except BaseException:
                if body is not None:
                    body.ended = True
                protocol.deadline = None
                protocol.close()
                raise
            if span is not None:
                span.event("client.first_byte")
            # From here nobody may be waiting: a deadline that passes then
            # ends the connection itself (a response nobody reads or closes).
            deadline.on_expire = partial(state.expire, protocol, deadline)
            # Until someone reads the body, the response holds a pool slot:
            # the tick ends it after idle_connection_timeout.
            protocol.unread = True
            headers = protocol.headers
            assert headers is not None
            return Response(
                protocol.status_code,
                headers,
                request=request,
                http_version=protocol.http_version or "HTTP/1.1",
                body=body,
            )

    async def _exchange_h2(
        self,
        state: LoopState,
        conn: H2Connection,
        request: Request,
        deadline: Deadline,
        span: Any,
    ) -> Response:
        stream: H2Stream | None = None
        body: H2NetBody | None = None
        try:
            try:
                stream, upload = start_h2_request(conn, request)
            except RuntimeError as exc:  # closed under us: nothing was sent
                raise _StreamFailed(str(exc), unprocessed=True) from None
            stream.deadline = deadline
            body = H2NetBody(stream, state, deadline)
            if upload is not None:
                await send_h2_body(
                    stream, upload, None, None, lambda aw, _d, _i: waiting(deadline, aw)
                )
            await body.head(None, None)
        except ProtocolError as exc:
            if body is not None:
                body.ended = True
            if stream is None:
                raise
            stream.deadline = None
            stream.reset()
            if conn.connect_failed:
                raise ConnectError(
                    conn.failure or str(exc),
                    help_text="Check that the server speaks HTTP/2 on this port "
                    "(cleartext_http2=True needs prior knowledge).",
                ) from None
            raise _StreamFailed(
                str(exc),
                unprocessed=stream.retry,
                nothing_received=not stream.received and conn.closed,
            ) from None
        except BaseException:
            if body is not None:
                body.ended = True
            if stream is not None:
                stream.deadline = None
                stream.reset()
            raise
        if span is not None:
            span.event("client.first_byte")
        # From here nobody may be waiting: a deadline that passes resets the
        # stream itself (a response nobody reads or closes), and so does
        # idle_connection_timeout for a response nobody starts to read.
        deadline.on_expire = partial(state.expire_stream, stream, deadline)
        deadline.unread_after = self.idle_connection_timeout or 0.0
        headers = stream.headers
        assert headers is not None
        return Response(
            stream.status_code,
            headers,
            request=request,
            http_version="HTTP/2",
            body=body,
        )

    # -- closing --------------------------------------------------------------

    async def aclose(self) -> None:
        """Close every connection on every loop; later requests raise. Runs twice safely.

        A running loop closes its own connections: this one at once, others
        through `call_soon_threadsafe` (waited for, with a deadline). A loop
        that is closed or not running is never waited on: its state is
        dropped at once and taken off its tick. Requests still running on
        this transport end with an error; nothing of it stays on any tick.
        """
        self._closed = True
        with self._states_lock:
            states = list(self._states.items())
        try:
            current: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        waits: dict[concurrent.futures.Future[None], LoopState] = {}
        for loop, state in states:
            if loop is current or loop.is_closed() or not loop.is_running():
                state.close()
                continue
            done: concurrent.futures.Future[None] = concurrent.futures.Future()

            def close(state: LoopState = state, done: Any = done) -> None:
                try:
                    state.close()
                finally:
                    done.set_result(None)

            try:
                loop.call_soon_threadsafe(close)
            except RuntimeError:
                state.close()  # closed in the meantime
                continue
            waits[done] = state
        if waits:
            if current is None:
                concurrent.futures.wait(list(waits), timeout=_CLOSE_WAIT)
            else:
                await asyncio.wait(
                    [asyncio.wrap_future(f) for f in waits], timeout=_CLOSE_WAIT
                )
            for done, state in waits.items():
                loop = state.loop
                if not done.done() and (loop.is_closed() or not loop.is_running()):
                    # The loop stopped before it ran the close: drop it now.
                    state.close()

    def stats(self) -> tuple[int, int, int]:
        """(event loops, open connections, idle connections) across every loop."""
        with self._states_lock:
            states = list(self._states.values())
        open_total = idle_total = 0
        for state in states:
            n_open, n_idle = state.counts()
            open_total += n_open
            idle_total += n_idle
        return len(states), open_total, idle_total

    def __repr__(self) -> str:
        loops, n_open, n_idle = self.stats()
        closed = " closed" if self._closed else ""
        return f"<Transport{closed} loops={loops} connections={n_open} idle={n_idle}>"


class _StreamFailed(ProtocolError):
    """An HTTP/2 exchange failed; whether it may be sent again."""

    def __init__(
        self, message: str, *, unprocessed: bool, nothing_received: bool = False
    ) -> None:
        super().__init__(message)
        self.unprocessed = unprocessed
        self.nothing_received = nothing_received


def _closed_error() -> Exception:
    from stario.http.client.errors import ClientError

    return ClientError(
        "This transport is closed.",
        help_text="Keep the client (and its transport) open while requests run.",
    )
