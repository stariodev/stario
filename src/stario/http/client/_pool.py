"""One event loop's connections for one `Transport`: HTTP/1.1 and HTTP/2.

A `LoopState` lives on its loop object (design, section 7) and only that
loop's thread touches it, so nothing here is locked. It holds:

- `idle`: per origin, the HTTP/1.1 connections that finished a response and
  may take another (last in, first out).
- `h2`: per origin, the HTTP/2 connections. All requests share the first
  one with a free stream; another opens only when every one is at the
  server's `MAX_CONCURRENT_STREAMS` (or going away).
- `kinds`: per origin, the protocol its last connection spoke ("h1" or
  "h2"), learned from ALPN.
- `dialing`: per origin, a connection being opened that may be HTTP/2.
  Requests that arrive meanwhile wait for it instead of opening their own:
  concurrent first requests to a new origin make one dial.
- `open`: per origin, how many connections exist or are being opened; the
  per-host limit counts these, of both protocols.
- `waiters`: per origin, requests waiting for a slot under the limit or a
  free HTTP/2 stream.

Connections are registered with the loop's `Connections` tick, which closes
a pooled one after `idle_connection_timeout` and, when the loop's server
drains, closes the idle ones and keeps no busy one for reuse.

The loop's end closes everything: a suspended async generator is registered
with the loop, and `loop.shutdown_asyncgens()` (which `asyncio.run` and
`asyncio.Runner` call before closing a loop) runs its `finally`.
"""

from __future__ import annotations

import asyncio
from asyncio import CancelledError, current_task, iscoroutine, shield
from collections import deque
from collections.abc import AsyncGenerator, Callable
from contextlib import suppress
from typing import Any

from stario.http.client._dial import H1_ONLY, PRIOR, Destination, dial
from stario.http.client._errors import ClientError, ProtocolError
from stario_cython.client import (
    FIRED_CONNECT,
    FIRED_UNREAD,
    ClientProtocol,
    Deadline,
    H2Connection,
    H2Stream,
)
from stario_cython.exchange import Connections, freeze_code, loop_connections

type Key = tuple[str, str, int]
type Connection = ClientProtocol | H2Connection


async def waiting(deadline: Deadline, awaitable: Any, *, idle: bool = True) -> Any:
    """Await under `deadline`: the tick cancels this task when it passes.

    The cancel the tick asked for becomes `TimeoutError`; any other cancel
    goes on as it is. `idle=False` (connecting, waiting for a pool slot)
    leaves the idle timeout out: no bytes are due then.
    """
    if deadline.fired:
        if iscoroutine(awaitable):
            awaitable.close()
        raise timeout_error(deadline)
    task = current_task()
    assert task is not None
    cancelling = task.cancelling()
    deadline.task = task
    deadline.idle_on = idle
    deadline.rearm()
    try:
        result = await awaitable
    except CancelledError:
        if deadline.fired and task.uncancel() <= cancelling:
            raise timeout_error(deadline) from None
        raise
    finally:
        deadline.task = None
        deadline.idle_on = True
    if idle and deadline.gap_passed():  # the wait itself was longer than stall_timeout
        raise timeout_error(deadline)
    return result


def timeout_error(deadline: Deadline, *, ended: bool = False) -> TimeoutError:
    """The error for the deadline that fired; `ended`: the tick already ended
    the response, and the caller reads it only now."""
    if deadline.fired == FIRED_UNREAD:
        return TimeoutError(
            "The response was never read: it was ended (its HTTP/1.1 connection "
            "closed, its HTTP/2 stream reset) after idle_connection_timeout. Read "
            "the body, or use `async with client.stream(...)`, right after the "
            "head arrives."
        )
    if deadline.fired == FIRED_CONNECT:
        return TimeoutError(
            "No connection within connect_timeout (DNS, TCP and TLS together)."
        )
    if deadline.fired == 2:  # FIRED_IDLE
        return TimeoutError(
            f"No bytes moved for {deadline.idle}s (stall_timeout); the exchange was ended."
        )
    if ended:
        return TimeoutError(
            "The exchange deadline (timeout) passed before the response was "
            "read; its connection was closed."
        )
    return TimeoutError()  # the client words the whole-exchange timeout


async def _closer(state: LoopState) -> AsyncGenerator[None]:
    try:
        yield
    finally:
        state.close()


class LoopState:
    """The connections one `Transport` has on one event loop."""

    __slots__ = (
        "_closer",
        "_forget",
        "closed",
        "connect_timeout",
        "connections",
        "deadlines",
        "destinations",
        "dialing",
        "h2",
        "idle",
        "idle_connection_timeout",
        "idle_limit",
        "kinds",
        "limit",
        "live",
        "loop",
        "max_header_bytes",
        "open",
        "ping_after",
        "ping_timeout",
        "waiters",
    )

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        *,
        limit: int | None,
        idle_limit: int | None = None,
        connect_timeout: float | None = None,
        idle_connection_timeout: float | None,
        max_header_bytes: int,
        forget: Callable[[asyncio.AbstractEventLoop], None],
        ping_after: float | None = None,
        ping_timeout: float | None = None,
    ) -> None:
        self.loop = loop
        self.connections: Connections = loop_connections(loop)
        self.limit = limit
        self.idle_limit = idle_limit
        self.connect_timeout = connect_timeout
        self.idle_connection_timeout = idle_connection_timeout
        self.max_header_bytes = max_header_bytes
        self.ping_after = ping_after
        self.ping_timeout = ping_timeout
        self.idle: dict[Key, list[ClientProtocol]] = {}
        self.h2: dict[Key, list[H2Connection]] = {}
        self.kinds: dict[Key, str] = {}
        self.dialing: dict[Key, asyncio.Future[None]] = {}
        self.open: dict[Key, int] = {}
        self.waiters: dict[Key, deque[asyncio.Future[None]]] = {}
        self.destinations: dict[Key, Destination] = {}
        self.live: set[Connection] = set()
        self.deadlines: set[Deadline] = set()
        self.closed = False
        self._forget = forget
        # Started at once, so the loop knows it before any connection opens.
        self._closer: Any = _closer(self)
        with suppress(StopIteration):
            self._closer.asend(None).send(None)

    # -- taking and giving back ---------------------------------------------

    async def acquire(
        self, key: Key, destination: Destination, deadline: Deadline, span: Any
    ) -> tuple[Connection, bool]:
        """A connection for `key`, and whether it was used before.

        HTTP/1.1: an idle connection, or a new one. HTTP/2: the first
        connection with a free stream; else wait for one being opened (or
        for its first SETTINGS), else open one. Over every limit, wait.
        """
        fixed = (
            "h1"
            if destination.mode == H1_ONLY
            else "h2"
            if destination.mode == PRIOR
            else None
        )
        while True:
            if self.closed:
                raise ClientError(
                    "This transport is closed on this event loop.",
                    help_text="Keep the client open while requests run.",
                )
            # Set on every turn: an origin with no connection left is forgotten.
            self.destinations[key] = destination
            if fixed is not None:
                self.kinds[key] = fixed
            kind = self.kinds.get(key)
            if kind != "h1":
                pending: asyncio.Future[None] | None = None
                own = False  # `pending` is this request's own waiter
                for conn in self.h2.get(key, ()):
                    if conn.can_take and (conn.settings_received or not conn.active):
                        return conn, conn.streams_opened > 0
                    if (
                        conn.usable
                        and conn.settings_received
                        and not conn.active
                        and conn.remote_max_streams == 0
                    ):
                        conn.no_reuse()
                        raise _no_streams()
                    if conn.usable and not conn.settings_received and pending is None:
                        # Until its first SETTINGS the server's stream limit is
                        # unknown: one stream goes at once, the rest wait for
                        # the real limit rather than open another connection.
                        pending, own = self._key_waiter(key), True
                if pending is None:
                    pending = self.dialing.get(key)
                if pending is not None:
                    try:
                        await waiting(deadline, shield(pending), idle=False)
                    except BaseException:
                        if own:
                            self._waiter_left(key, pending)
                        raise
                    continue
            else:
                stack = self.idle.get(key)
                while stack:
                    protocol = stack.pop()
                    protocol.pooled = False
                    if protocol.reusable and not protocol.transport.is_closing():
                        return protocol, True
                    protocol.close()
            count = self.open.get(key, 0)
            if self.limit is None or count < self.limit:
                self.open[key] = count + 1
                dialed: asyncio.Future[None] | None = None
                if kind != "h1":
                    dialed = self.dialing[key] = self.loop.create_future()
                try:
                    conn = await self._open(key, destination, deadline, span)
                except BaseException:
                    if dialed is not None and self.dialing.get(key) is dialed:
                        del self.dialing[key]  # first, so the origin can be forgotten
                    self._slot_freed(key)
                    raise
                finally:
                    if dialed is not None:
                        if self.dialing.get(key) is dialed:
                            del self.dialing[key]
                        if not dialed.done():
                            dialed.set_result(None)
                if isinstance(conn, H2Connection):
                    self.kinds[key] = "h2"
                    if conn.can_take:
                        return conn, False
                    if conn.closed:
                        raise _lost_at_once(conn)
                    continue  # the server's first SETTINGS allow no stream yet
                self.kinds[key] = "h1"
                return conn, False
            await self._wait_for_slot(key, deadline)

    def _key_waiter(self, key: Key) -> asyncio.Future[None]:
        """A future woken by the next change on `key` (a stream or connection ended, SETTINGS)."""
        future: asyncio.Future[None] = self.loop.create_future()
        self.waiters.setdefault(key, deque()).append(future)
        return future

    def _make(self, http2: bool) -> Connection:
        if http2:
            return H2Connection(
                self.loop,
                max_header_bytes=self.max_header_bytes,
                ping_after=self.ping_after or 0.0,
                ping_timeout=self.ping_timeout or 0.0,
                idle_close_after=self.idle_connection_timeout or 0.0,
                settings_timeout=self.connect_timeout or 0.0,
            )
        return ClientProtocol(self.loop, max_header_bytes=self.max_header_bytes)

    async def _open(
        self, key: Key, destination: Destination, deadline: Deadline, span: Any
    ) -> Connection:
        loop = self.loop
        if self.connect_timeout is not None:
            deadline.connect_at = loop.time() + self.connect_timeout
        try:
            conn: Connection = await waiting(
                deadline, dial(loop, destination, self._make, span), idle=False
            )
        finally:
            deadline.connect_at = 0.0
        if self.closed:
            if isinstance(conn, H2Connection):
                conn.abort()
            else:
                conn.close()
            raise ClientError("Transport is closed")
        conn.pool_key = key
        self.connections.watch(conn, loop)
        self.live.add(conn)
        if isinstance(conn, H2Connection):
            self.h2.setdefault(key, []).append(conn)
            conn.on_change = self._changed
            conn.on_lost = self._lost_h2
            if conn.closed:
                conn.on_lost = None
                self._lost_h2(conn)
            elif self.closed:
                conn.abort()
            return conn
        conn.idle_close_after = self.idle_connection_timeout or 0.0
        conn.on_lost = self._lost
        if conn.closed:  # lost between the handshake and here
            conn.on_lost = None
            self._lost(conn)
        elif self.closed:
            conn.close()
        return conn

    async def _wait_for_slot(self, key: Key, deadline: Deadline) -> None:
        future = self._key_waiter(key)
        try:
            await waiting(deadline, future, idle=False)
        except BaseException:
            self._waiter_left(key, future)
            raise

    def _waiter_left(self, key: Key, future: asyncio.Future[None]) -> None:
        """A request stopped waiting (cancelled, timed out): its waiter must
        not stay queued, where it would take a wake meant for another."""
        queue = self.waiters.get(key)
        if queue is not None and future in queue:
            queue.remove(future)
            if not queue:
                del self.waiters[key]
        elif future.done() and not future.cancelled():
            self._wake_one(key)  # the wake meant for this request goes on

    def _wake_one(self, key: Key) -> None:
        queue = self.waiters.get(key)
        while queue:
            future = queue.popleft()
            if not future.done():
                future.set_result(None)
                return

    def _wake_all(self, key: Key) -> None:
        queue = self.waiters.pop(key, None)
        while queue:
            future = queue.popleft()
            if not future.done():
                future.set_result(None)

    def _changed(self, conn: H2Connection) -> None:
        """An HTTP/2 connection changed (a stream ended, SETTINGS, GOAWAY): waiters look again."""
        self._wake_all(conn.pool_key)

    def _slot_freed(self, key: Key) -> None:
        count = self.open.get(key, 0) - 1
        if count > 0:
            self.open[key] = count
        else:
            self.open.pop(key, None)
            if not self.waiters.get(key) and key not in self.dialing:
                # The last connection to this origin is gone and nobody waits
                # for one: forget the origin, or a program that calls many
                # hosts would keep an entry for each of them for good.
                self.waiters.pop(key, None)
                self.kinds.pop(key, None)
                self.destinations.pop(key, None)
        self._wake_one(key)

    def release(self, protocol: ClientProtocol) -> None:
        """A response was read to the end: keep the connection, or close it."""
        key = protocol.pool_key
        if self.closed or not protocol.reusable or protocol.transport.is_closing():
            protocol.close()
            return
        protocol.deadline = None
        stack = self.idle.get(key)
        if (
            self.idle_limit is not None
            and (len(stack) if stack is not None else 0) >= self.idle_limit
            and not self.waiters.get(key)  # a waiting request takes it at once
        ):
            # Over max_idle_connections_per_host: this one is not kept.
            protocol.close()
            return
        if stack is None:
            stack = []
            self.idle[key] = stack
        protocol.pooled = True
        stack.append(protocol)
        self._wake_one(key)

    def _lost_h2(self, conn: H2Connection) -> None:
        key = conn.pool_key
        self.connections.unwatch(conn)
        self.live.discard(conn)
        conns = self.h2.get(key)
        if conns is not None:
            if conn in conns:
                conns.remove(conn)
            if not conns:
                del self.h2[key]
        self._slot_freed(key)
        self._wake_all(key)

    def _lost(self, protocol: ClientProtocol) -> None:
        """A connection closed (either side): forget it, free its slot."""
        key = protocol.pool_key
        self.connections.unwatch(protocol)
        self.live.discard(protocol)
        stack = self.idle.get(key)
        if stack and protocol in stack:
            stack.remove(protocol)
        if stack is not None and not stack:
            del self.idle[key]
        self._slot_freed(key)

    # -- closing --------------------------------------------------------------

    def close(self) -> None:
        """Close every connection and take all of this state off the loop's tick.

        Idle connections close gracefully; busy ones are aborted, and the
        requests on them end with an error. Later requests on this loop
        raise. Runs twice safely, from the owning loop, or from any thread
        once that loop is closed or not running (then nothing is scheduled
        on a closed loop: its sockets close when they are collected).
        """
        loop_alive = not self.loop.is_closed()
        for deadline in list(self.deadlines):
            self.unwatch(deadline)
        for conn in list(self.live):
            conn.on_lost = None
            self.connections.unwatch(conn)
            if isinstance(conn, H2Connection):
                conn.on_change = None
                if loop_alive:
                    with suppress(Exception):
                        conn.abort("The transport was closed while this request ran")
                continue
            conn.no_reuse()
            conn.pooled = False
            conn.deadline = None
            if loop_alive:
                with suppress(Exception):
                    conn.close()
        self.live.clear()
        self.idle.clear()
        self.h2.clear()
        self.open.clear()
        self.destinations.clear()
        self.kinds.clear()
        for future in self.dialing.values():
            if not future.done() and loop_alive:
                future.set_result(None)
        self.dialing.clear()
        if self.closed:
            return
        self.closed = True
        for queue in self.waiters.values():
            for future in queue:
                if not future.done() and loop_alive:
                    future.set_result(None)  # they wake, see `closed` and raise
        self.waiters.clear()
        self._forget(self.loop)
        closer = self._closer
        if closer.ag_frame is not None and not closer.ag_running:
            # Finish the generator here, so it is not finalized on a closed loop.
            with suppress(StopIteration, RuntimeError):
                closer.aclose().send(None)

    # -- request deadlines ----------------------------------------------------

    def watch(self, deadline: Deadline) -> None:
        self.deadlines.add(deadline)
        self.connections.watch(deadline, self.loop)

    def unwatch(self, deadline: Deadline) -> None:
        deadline.on_expire = None
        self.deadlines.discard(deadline)
        self.connections.unwatch(deadline)

    def expire(self, protocol: ClientProtocol, deadline: Deadline) -> None:
        """A deadline passed with no task waiting (nobody reads the response)."""
        self.unwatch(deadline)
        protocol.deadline = None
        protocol.close()

    def expire_stream(self, stream: H2Stream, deadline: Deadline) -> None:
        """The same for an HTTP/2 response: the stream is reset, the connection stays."""
        self.unwatch(deadline)
        stream.deadline = None
        stream.reset()

    def counts(self) -> tuple[int, int]:
        """(open connections, idle connections), for `repr` (read from any thread)."""
        idle = sum(len(s) for s in list(self.idle.values()))
        idle += sum(
            1 for conns in list(self.h2.values()) for c in conns if not c.active
        )
        return len(self.live), idle


def _no_streams() -> Exception:
    return ProtocolError(
        "The server allows no stream on its HTTP/2 connection "
        "(SETTINGS_MAX_CONCURRENT_STREAMS is 0)",
        help_text="The server is refusing work; try again later, or use "
        "Transport(http2=False).",
    )


def _lost_at_once(conn: H2Connection) -> Exception:
    return ProtocolError(
        f"The new HTTP/2 connection failed at once: {conn.failure or 'closed'}"
    )


freeze_code(globals())
