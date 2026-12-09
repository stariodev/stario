"""Opening one connection: DNS, TCP, a proxy tunnel, TLS, and the protocol.

Each step is its own call so that the request's span gets an event for each
(`client.dns`, `client.connect`, `client.tls`), and so that a proxy tunnel
and a direct connection share the TLS step. The whole of it runs under the
request's `Deadline` (`connect_at` and the exchange deadline), so a stall at
any step is cut by the loop's tick.

The protocol object is made last, from what TLS negotiated by ALPN (`h2` or
`http/1.1`), or from the route for cleartext. Until then the socket's bytes
are held by a small buffering protocol, so a server that speaks first (an
HTTP/2 server sends its SETTINGS right after the handshake) loses nothing.
"""

from __future__ import annotations

import asyncio
import codecs
import concurrent.futures.thread  # noqa: F401  (see below)
import socket
import ssl
import sys
from asyncio.sslproto import SSLProtocol
from collections import deque
from collections.abc import Callable
from typing import Any

from stario.http.client.errors import ConnectError
from stario.http.client.proxy import Proxy
from stario_cython.client import untouched_bytearray

# A first lookup of a host name imports these: asyncio runs `getaddrinfo` in
# its default executor, and the socket module encodes the name with the
# `idna` codec. Loaded here (50 KB), so a first request imports nothing.
codecs.lookup("idna")

# Proxies answer CONNECT with a short head; refuse a longer one.
_MAX_CONNECT_HEAD = 16 * 1024
# Bytes a server may send before the protocol object takes the socket over
# (an HTTP/2 server's first SETTINGS is a few dozen).
_MAX_EARLY = 1024 * 1024

# An address that has not answered after this many seconds keeps trying while
# the next one starts (RFC 8305 recommends 250 ms).
ATTEMPT_DELAY = 0.25

# How a route speaks HTTP: by ALPN over TLS (h2 when the server picks it),
# HTTP/1.1 only, or HTTP/2 with prior knowledge (cleartext_http2).
ALPN = "alpn"
H1_ONLY = "h1"
PRIOR = "prior"


class Route:
    """Where a connection for one origin goes: directly, or through a proxy."""

    __slots__ = ("host", "mode", "port", "proxy", "scheme", "tls")

    def __init__(
        self,
        scheme: str,
        host: str,
        port: int,
        proxy: Proxy | None,
        tls: ssl.SSLContext | None,
        mode: str = H1_ONLY,
    ) -> None:
        self.scheme = scheme
        self.host = host
        self.port = port
        self.proxy = proxy
        self.tls = tls
        self.mode = mode

    @property
    def absolute_form(self) -> bool:
        """Requests go to an HTTP proxy in absolute form (an `http` target via a proxy)."""
        return self.proxy is not None and self.scheme == "http"

    def __repr__(self) -> str:
        via = f" via {self.proxy.url}" if self.proxy is not None else ""
        return f"<Route {self.scheme}://{self.host}:{self.port}{via}>"


class _Dial(asyncio.Protocol):
    """The socket's protocol until it is handed over: collects a CONNECT answer."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self.transport: Any = None
        self.buffer = bytearray()
        self.lost = False
        self.waiter: asyncio.Future[None] | None = None

    def connection_made(self, transport: Any) -> None:
        self.transport = transport

    def data_received(self, data: bytes) -> None:
        if len(self.buffer) + len(data) > _MAX_EARLY:
            self.lost = True
            if self.transport is not None:
                self.transport.abort()
        else:
            self.buffer += data
        self._wake()

    def eof_received(self) -> bool:
        self.lost = True
        self._wake()
        return False

    def connection_lost(self, exc: BaseException | None) -> None:
        self.lost = True
        self._wake()

    def wait(self) -> asyncio.Future[None]:
        self.waiter = self.loop.create_future()
        return self.waiter

    def _wake(self) -> None:
        if self.waiter is not None and not self.waiter.done():
            self.waiter.set_result(None)


def _ip_literal(host: str) -> bool:
    try:
        socket.inet_pton(socket.AF_INET6 if ":" in host else socket.AF_INET, host)
    except OSError:
        return False
    return True


async def _resolve(
    loop: asyncio.AbstractEventLoop, host: str, port: int, span: Any
) -> list[tuple[int, str]]:
    if _ip_literal(host):
        return [(socket.AF_INET6 if ":" in host else socket.AF_INET, host)]
    try:
        infos = await loop.getaddrinfo(
            host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP
        )
    except socket.gaierror as exc:
        raise ConnectError(
            f"Could not resolve the host {host!r}: {exc.strerror or exc}",
            context={"host": host},
            help_text="Check the host name in the URL, and this machine's DNS.",
        ) from exc
    addresses: list[tuple[int, str]] = []
    for family, _type, _proto, _name, sockaddr in infos:
        entry = (family, str(sockaddr[0]))
        if entry not in addresses:
            addresses.append(entry)
    if span is not None:
        span.event(
            "client.dns",
            {"server.address": host, "client.dns.addresses": len(addresses)},
        )
    return addresses


def _interleave(addresses: list[tuple[int, str]]) -> list[tuple[int, str]]:
    """Addresses with the families taking turns, the first family first (RFC 8305)."""
    families: dict[int, list[tuple[int, str]]] = {}
    for entry in addresses:
        families.setdefault(entry[0], []).append(entry)
    if len(families) < 2:
        return addresses
    out: list[tuple[int, str]] = []
    rows = list(families.values())
    for i in range(max(len(row) for row in rows)):
        out.extend(row[i] for row in rows if i < len(row))
    return out


async def _connect(
    loop: asyncio.AbstractEventLoop, family: int, address: str, port: int
) -> tuple[asyncio.Transport, _Dial, str]:
    dial = _Dial(loop)
    transport, _ = await loop.create_connection(
        lambda: dial, address, port, family=family
    )
    return transport, dial, address


def _drop(task: asyncio.Task[tuple[asyncio.Transport, _Dial, str]]) -> None:
    """An attempt nobody waits for any more: close what it opened."""
    if not task.cancelled() and task.exception() is None:
        task.result()[0].abort()


async def _tcp(
    loop: asyncio.AbstractEventLoop, host: str, port: int, span: Any
) -> tuple[asyncio.Transport, _Dial]:
    """A TCP connection to the first address that answers.

    Addresses are tried in DNS order with the families taking turns. An
    address that fails gives way to the next at once; one that does not
    answer within `ATTEMPT_DELAY` keeps trying while the next one starts
    (RFC 8305, "Happy Eyeballs"), so one dead address does not use up
    `connect_timeout`. The first connection wins and the others are dropped.
    """
    addresses = _interleave(await _resolve(loop, host, port, span))
    errors: list[str] = []
    won: tuple[asyncio.Transport, _Dial, str] | None = None
    if len(addresses) == 1:  # the common case: no task, no race
        family, address = addresses[0]
        try:
            won = await _connect(loop, family, address, port)
        except OSError as exc:
            errors.append(f"{address}: {exc.strerror or exc}")
        addresses = []
    waiting = deque(addresses)
    attempts: dict[asyncio.Task[tuple[asyncio.Transport, _Dial, str]], str] = {}
    try:
        while won is None and (waiting or attempts):
            if waiting:
                family, address = waiting.popleft()
                attempts[loop.create_task(_connect(loop, family, address, port))] = (
                    address
                )
            done, _ = await asyncio.wait(
                attempts,
                timeout=ATTEMPT_DELAY if waiting else None,
                return_when=asyncio.FIRST_COMPLETED,
            )
            fatal: BaseException | None = None
            for task in done:
                address = attempts.pop(task)
                exc = None if task.cancelled() else task.exception()
                if task.cancelled():
                    errors.append(f"{address}: cancelled")
                elif exc is None:
                    if won is None:
                        won = task.result()
                    else:
                        task.result()[0].abort()  # two answered in one turn
                elif isinstance(exc, OSError):
                    errors.append(f"{address}: {exc.strerror or exc}")
                else:
                    fatal = fatal or exc
            if fatal is not None:
                if won is not None:
                    won[0].abort()
                    won = None
                raise fatal
    finally:
        for task in attempts:
            task.cancel()
            task.add_done_callback(_drop)
    if won is None:
        raise ConnectError(
            f"Could not connect to {host}:{port} ({'; '.join(errors) or 'no address'})",
            context={"host": host, "port": port},
            help_text="Check that the server is running and that the port is right.",
        )
    transport, dial, address = won
    if span is not None:
        span.event(
            "client.connect",
            {"network.peer.address": address, "network.peer.port": port},
        )
    return transport, dial


async def _tunnel(
    transport: asyncio.Transport, dial: _Dial, route: Route, proxy: Proxy
) -> None:
    """`CONNECT host:port` through the proxy; returns once it answered 2xx."""
    authority = (
        f"[{route.host}]:{route.port}"
        if ":" in route.host
        else f"{route.host}:{route.port}"
    ).encode("ascii")
    head = b"CONNECT " + authority + b" HTTP/1.1\r\nhost: " + authority + b"\r\n"
    if proxy.authorization is not None:
        head += b"proxy-authorization: " + proxy.authorization + b"\r\n"
    transport.write(head + b"\r\n")
    while True:
        end = dial.buffer.find(b"\r\n\r\n")
        if end >= 0:
            break
        if len(dial.buffer) > _MAX_CONNECT_HEAD:
            raise ConnectError(
                f"The proxy {proxy.url} answered CONNECT with a head over "
                f"{_MAX_CONNECT_HEAD} bytes",
                help_text="Check the proxy URL: this does not look like an HTTP proxy.",
            )
        if dial.lost:
            raise ConnectError(
                f"The proxy {proxy.url} closed the connection during CONNECT",
                help_text="Check the proxy URL and that the proxy allows this target.",
            )
        await dial.wait()
    if len(dial.buffer) > end + 4:
        raise ConnectError(
            f"The proxy {proxy.url} sent bytes after its CONNECT answer",
            help_text="The proxy is not a plain HTTP CONNECT proxy.",
        )
    status_line = bytes(dial.buffer[: dial.buffer.find(b"\r\n")])
    parts = status_line.split(b" ", 2)
    status = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0
    if not parts[0].startswith(b"HTTP/1.") or not 200 <= status < 300:
        help_text = (
            "Put the credentials in the proxy URL: http://user:password@proxy:port."
            if status == 407
            else "Check that the proxy allows CONNECT to this host and port."
        )
        raise ConnectError(
            f"The proxy {proxy.url} refused CONNECT to {route.host}:{route.port}: "
            f"{status_line.decode('latin-1')!r}",
            help_text=help_text,
        )
    dial.buffer.clear()


class _LeanSSLProtocol(SSLProtocol):
    """asyncio's TLS layer with a read buffer that is not written up front.

    `SSLProtocol` reads the socket into `bytearray(256 * 1024)`, zero-filled,
    so every TLS connection kept 256 KiB resident from its first moment:
    80% of an idle connection's memory. This one gets a buffer of the same
    size from `untouched_bytearray`: reads keep their sizes and calls, and
    only the pages a read writes become resident.
    """

    max_size = 0  # what `SSLProtocol.__init__` allocates; the real size follows

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        size = SSLProtocol.max_size
        # An instance attribute over the class's 0: `get_buffer` reads it.
        vars(self)["max_size"] = size
        self._ssl_buffer = untouched_bytearray(size)
        self._ssl_buffer_view = memoryview(self._ssl_buffer)


_BASE_START_TLS = asyncio.BaseEventLoop.start_tls
# The steps below copy asyncio's and set two private attributes. They were
# read against CPython 3.12 to 3.15; a later Python takes asyncio's own
# `start_tls` (256 KiB more per connection) until its source is read too.
_LEAN_TLS = sys.version_info < (3, 16)


async def _start_tls(
    loop: asyncio.AbstractEventLoop,
    transport: asyncio.Transport,
    protocol: asyncio.BaseProtocol,
    context: ssl.SSLContext,
    server_hostname: str,
) -> asyncio.Transport | None:
    """`loop.start_tls` with `_LeanSSLProtocol` on asyncio's own loops.

    The steps of `BaseEventLoop.start_tls` for a client (3.12 to 3.15), on a
    loop that uses them as they are. A loop with a `start_tls` of its own
    (uvloop's TLS layer allocates its buffer without writing it) runs that.
    """
    if (
        not _LEAN_TLS
        or not isinstance(loop, asyncio.BaseEventLoop)
        or type(loop).start_tls is not _BASE_START_TLS  # a loop's own TLS
        or not getattr(transport, "_start_tls_compatible", False)
    ):
        return await loop.start_tls(
            transport, protocol, context, server_hostname=server_hostname
        )
    waiter = loop.create_future()
    tls_protocol = _LeanSSLProtocol(
        loop,
        protocol,
        context,
        waiter,
        False,
        server_hostname,
        call_connection_made=False,
    )
    # Paused first, so the TLS layer gets no data before `connection_made`.
    transport.pause_reading()
    transport.set_protocol(tls_protocol)
    made = loop.call_soon(tls_protocol.connection_made, transport)
    resumed = loop.call_soon(transport.resume_reading)
    try:
        await waiter
    except BaseException:
        transport.close()
        made.cancel()
        resumed.cancel()
        raise
    return tls_protocol._app_transport


async def _tls(
    loop: asyncio.AbstractEventLoop,
    transport: asyncio.Transport,
    route: Route,
    span: Any,
) -> tuple[asyncio.Transport, _Dial, str | None]:
    context = route.tls
    assert context is not None
    early = _Dial(loop)
    try:
        # One trailing dot (a fully qualified name) is not part of the name
        # in the certificate, nor of SNI; the Host header keeps the URL's.
        name = route.host[:-1] if route.host.endswith(".") else route.host
        tls = await _start_tls(loop, transport, early, context, name)
    except ssl.SSLCertVerificationError as exc:
        raise ConnectError(
            f"The TLS certificate of {route.host} is not valid: "
            f"{exc.verify_message or exc.reason}",
            context={"host": route.host},
            help_text="For a server with a private CA, pass "
            "tls=ssl.create_default_context(cafile=...) to the Transport. "
            "Verification is never switched off by a flag.",
        ) from exc
    except (ssl.SSLError, OSError) as exc:
        raise ConnectError(
            f"The TLS handshake with {route.host} failed: {exc}",
            context={"host": route.host},
            help_text="Check that the server speaks TLS 1.2 or newer on this port.",
        ) from exc
    if tls is None:  # the peer closed during the handshake
        raise ConnectError(
            f"The TLS handshake with {route.host} failed: the connection closed",
            context={"host": route.host},
        )
    early.transport = tls
    ssl_object = tls.get_extra_info("ssl_object")
    alpn = ssl_object.selected_alpn_protocol() if ssl_object is not None else None
    if alpn not in (None, "http/1.1", "h2") or (alpn == "h2" and route.mode != ALPN):
        tls.abort()
        raise ConnectError(
            f"The server {route.host} chose {alpn!r} by ALPN, which this transport "
            "does not speak" + (" (http2=False)" if alpn == "h2" else ""),
            help_text="The SSLContext passed as tls= offers protocols this "
            "transport does not use; offer only 'h2' and 'http/1.1' (and only "
            "'http/1.1' with http2=False: tls_context(..., http2=False)).",
        )
    if span is not None:
        span.event(
            "client.tls",
            {
                "tls.protocol.version": ssl_object.version() if ssl_object else "",
                "tls.alpn": alpn or "",
            },
        )
    return tls, early, alpn


async def dial[P: asyncio.BaseProtocol](
    loop: asyncio.AbstractEventLoop,
    route: Route,
    make: Callable[[bool], P],
    span: Any,
) -> P:
    """Open the connection for `route`; `make(http2)` builds the protocol for it.

    `http2` is True when ALPN picked `h2`, or the route speaks HTTP/2 with
    prior knowledge. The protocol gets `connection_made` and any bytes the
    server already sent. Raises `ConnectError`; anything opened is closed
    again on any failure, cancellation included.
    """
    proxy = route.proxy
    host, port = (
        (proxy.host, proxy.port) if proxy is not None else (route.host, route.port)
    )
    transport, socket_protocol = await _tcp(loop, host, port, span)
    try:
        if proxy is not None and route.scheme == "https":
            await _tunnel(transport, socket_protocol, route, proxy)
        if socket_protocol.lost:
            raise ConnectError(
                f"{host}:{port} closed the connection before the request",
                help_text="Check that the server speaks HTTP on this port.",
            )
        if socket_protocol.buffer:
            raise ConnectError(
                f"{host}:{port} sent bytes before the request",
                help_text="Check that the server speaks HTTP on this port.",
            )
        if route.scheme == "https":
            tls, early, alpn = await _tls(loop, transport, route, span)
            transport = tls
            http2 = alpn == "h2"
            if early.buffer and not http2:
                raise ConnectError(
                    f"{route.host}:{route.port} sent bytes before the request",
                    help_text="Check that the server speaks HTTP on this port.",
                )
        else:
            early, http2 = socket_protocol, route.mode == PRIOR
        protocol = make(http2)
        transport.set_protocol(protocol)
        protocol.connection_made(transport)
        if early.buffer:
            protocol.data_received(bytes(early.buffer))  # type: ignore[attr-defined]
            early.buffer.clear()
        if early.lost:
            protocol.connection_lost(None)
        return protocol
    except BaseException:
        transport.abort()
        raise
