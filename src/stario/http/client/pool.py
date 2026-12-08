"""One event loop's connections for one `Transport`: the HTTP/1.1 pool.

A `LoopState` lives on its loop object (design, section 7) and only that
loop's thread touches it, so nothing here is locked. It holds:

- `idle`: per origin, the connections that finished a response and may take
  another (last in, first out).
- `open`: per origin, how many connections exist or are being opened; the
  per-host limit counts these.
- `waiters`: per origin, requests waiting for a slot under the limit.

Connections are registered with the loop's `Connections` tick, which closes
a pooled one after `idle_connection_timeout` and, when the loop's server
drains, closes the idle ones and keeps no busy one for reuse.

The loop's end closes everything: a suspended async generator is registered
with the loop, and `loop.shutdown_asyncgens()` (which `asyncio.run` and
`asyncio.Runner` call before closing a loop) runs its `finally`.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncGenerator, Callable
from contextlib import suppress
from typing import Any

from stario.http.client.dial import Route, dial
from stario.http.client.errors import ClientError
from stario_cython.client import FIRED_CONNECT, FIRED_UNREAD, ClientProtocol, Deadline
from stario_cython.protocol import Connections, loop_connections

type Key = tuple[str, str, int]


async def waiting[T](deadline: Deadline, awaitable: Any, *, idle: bool = True) -> T:
    """Await under `deadline`: the tick cancels this task when it passes.

    The cancel the tick asked for becomes `TimeoutError`; any other cancel
    goes on as it is. `idle=False` (connecting, waiting for a pool slot)
    leaves the idle timeout out: no bytes are due then.
    """
    if deadline.fired:
        if asyncio.iscoroutine(awaitable):
            awaitable.close()
        raise timeout_error(deadline)
    task = asyncio.current_task()
    assert task is not None
    cancelling = task.cancelling()
    deadline.task = task
    deadline.idle_on = idle
    deadline.rearm()
    try:
        result = await awaitable
    except asyncio.CancelledError:
        if deadline.fired and task.uncancel() <= cancelling:
            raise timeout_error(deadline) from None
        raise
    finally:
        deadline.task = None
        deadline.idle_on = True
    if idle and deadline.gap_passed():  # the wait itself was longer than idle_timeout
        raise timeout_error(deadline)
    return result


def timeout_error(deadline: Deadline, *, ended: bool = False) -> TimeoutError:
    """The error for the deadline that fired; `ended`: the tick already ended
    the response, and the caller reads it only now."""
    if deadline.fired == FIRED_UNREAD:
        return TimeoutError(
            "The response was never read: its connection was closed after "
            "idle_connection_timeout. Read the body, or use `async with "
            "client.stream(...)`, right after the head arrives."
        )
    if deadline.fired == FIRED_CONNECT:
        return TimeoutError(
            "No connection within connect_timeout (DNS, TCP and TLS together)."
        )
    if deadline.fired == 2:  # FIRED_IDLE
        return TimeoutError(
            f"No bytes moved for {deadline.idle}s (idle_timeout); the exchange was ended."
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
        "idle",
        "idle_connection_timeout",
        "limit",
        "live",
        "loop",
        "max_header_bytes",
        "open",
        "routes",
        "waiters",
    )

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        *,
        limit: int | None,
        connect_timeout: float | None,
        idle_connection_timeout: float | None,
        max_header_bytes: int,
        forget: Callable[[asyncio.AbstractEventLoop], None],
    ) -> None:
        self.loop = loop
        self.connections: Connections = loop_connections(loop)
        self.limit = limit
        self.connect_timeout = connect_timeout
        self.idle_connection_timeout = idle_connection_timeout
        self.max_header_bytes = max_header_bytes
        self.idle: dict[Key, list[ClientProtocol]] = {}
        self.open: dict[Key, int] = {}
        self.waiters: dict[Key, deque[asyncio.Future[None]]] = {}
        self.routes: dict[Key, Route] = {}
        self.live: set[ClientProtocol] = set()
        self.deadlines: set[Deadline] = set()
        self.closed = False
        self._forget = forget
        # Started at once, so the loop knows it before any connection opens.
        self._closer: Any = _closer(self)
        with suppress(StopIteration):
            self._closer.asend(None).send(None)

    # -- taking and giving back ---------------------------------------------

    async def acquire(
        self, key: Key, route: Route, deadline: Deadline, span: Any
    ) -> tuple[ClientProtocol, bool]:
        """A connection for `key`: an idle one (reused=True) or a new one."""
        while True:
            if self.closed:
                raise ClientError(
                    "This transport is closed on this event loop.",
                    help_text="Keep the client open while requests run.",
                )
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
                try:
                    protocol = await self._open(key, route, deadline, span)
                except BaseException:
                    self._slot_freed(key)
                    raise
                return protocol, False
            await self._wait_for_slot(key, deadline)

    async def _open(
        self, key: Key, route: Route, deadline: Deadline, span: Any
    ) -> ClientProtocol:
        loop = self.loop
        protocol = ClientProtocol(loop, max_header_bytes=self.max_header_bytes)
        if self.connect_timeout is not None:
            deadline.connect_at = loop.time() + self.connect_timeout
        try:
            await waiting(deadline, dial(loop, route, protocol, span), idle=False)
        finally:
            deadline.connect_at = 0.0
        protocol.pool_key = key
        protocol.idle_close_after = self.idle_connection_timeout or 0.0
        self.connections.watch(protocol, loop)
        self.live.add(protocol)
        protocol.on_lost = self._lost
        if protocol.closed:  # lost between the handshake and here
            protocol.on_lost = None
            self._lost(protocol)
        elif self.closed:
            protocol.close()
        return protocol

    async def _wait_for_slot(self, key: Key, deadline: Deadline) -> None:
        future: asyncio.Future[None] = self.loop.create_future()
        queue = self.waiters.setdefault(key, deque())
        queue.append(future)
        try:
            await waiting(deadline, future, idle=False)
        except BaseException:
            if future in queue:
                queue.remove(future)
            elif future.done() and not future.cancelled():
                self._wake_one(key)  # the wake meant for this request goes on
            raise

    def _wake_one(self, key: Key) -> None:
        queue = self.waiters.get(key)
        while queue:
            future = queue.popleft()
            if not future.done():
                future.set_result(None)
                return

    def _slot_freed(self, key: Key) -> None:
        count = self.open.get(key, 0) - 1
        if count > 0:
            self.open[key] = count
        else:
            self.open.pop(key, None)
        self._wake_one(key)

    def release(self, protocol: ClientProtocol) -> None:
        """A response was read to the end: keep the connection, or close it."""
        key = protocol.pool_key
        if self.closed or not protocol.reusable or protocol.transport.is_closing():
            protocol.close()
            return
        protocol.deadline = None
        protocol.pooled = True
        self.idle.setdefault(key, []).append(protocol)
        self._wake_one(key)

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
        for protocol in list(self.live):
            protocol.no_reuse()
            protocol.pooled = False
            protocol.on_lost = None
            protocol.deadline = None
            self.connections.unwatch(protocol)
            if loop_alive:
                with suppress(Exception):
                    protocol.close()
        self.live.clear()
        self.idle.clear()
        self.open.clear()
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

    def counts(self) -> tuple[int, int]:
        """(open connections, idle connections), for `repr` (read from any thread)."""
        return len(self.live), sum(len(s) for s in list(self.idle.values()))
