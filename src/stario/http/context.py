"""Request-scoped handler bundle: Protocol plus route match and ``alive()``.

Production ``c`` is the Cython ``RequestHandle`` (one per handler call, in front
of the pooled ``RequestExchange``). ``TestClient`` runs the production protocol
and ``RequestHandle`` too. ``StateKey``, ``Match``, and ``_Alive`` stay as small
Python helpers.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable, Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Protocol, overload

from stario.exceptions import StarioError
from stario.telemetry.core import Span
from stario_cython.exchange import freeze

_NO_PARAMS: MappingProxyType[str, str] = MappingProxyType({})


class StateKey[T]:
    """Typed identity key for per-request state (`c.get`, `c.set`, `c.require`, `c.delete`).

    Define keys at module scope:

    ```python
    USER: StateKey[User] = StateKey("user")
    ```

    Keys compare by object identity, so two modules defining `StateKey("user")`
    never collide.
    """

    __slots__ = ("name",)

    name: str

    def __init__(self, name: str) -> None:
        if not isinstance(name, str) or not name:
            raise StarioError(
                "StateKey name must be a non-empty string",
                context={"name": name},
            )
        object.__setattr__(self, "name", name)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("StateKey is immutable")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("StateKey is immutable")

    def __repr__(self) -> str:
        return f"StateKey({self.name!r})"


class Match:
    """Immutable hit: pattern plus this request's captures."""

    __slots__ = ("params", "pattern")

    pattern: str
    params: Mapping[str, str]

    def __init__(
        self,
        pattern: str,
        params: Mapping[str, str] = _NO_PARAMS,
    ) -> None:
        object.__setattr__(self, "pattern", pattern)
        if not params:
            frozen: Mapping[str, str] = _NO_PARAMS
        elif isinstance(params, MappingProxyType):
            frozen = params
        else:
            frozen = MappingProxyType(params)
        object.__setattr__(self, "params", frozen)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("Match is immutable")

    def __repr__(self) -> str:
        if not self.pattern:
            return "Match.empty"
        return f"Match({self.pattern!r})"

    @classmethod
    def empty(cls) -> Match:
        """Unmatched 404 / 405 sentinel."""
        return EMPTY_MATCH


EMPTY_MATCH = Match.__new__(Match)
object.__setattr__(EMPTY_MATCH, "pattern", "")
object.__setattr__(EMPTY_MATCH, "params", _NO_PARAMS)
freeze(EMPTY_MATCH)

if TYPE_CHECKING:
    from stario.http.app import App
    from stario.http.request import Request
    from stario.http.writer import Writer


class Context(Protocol):
    """Per-request bundle passed to every handler and middleware."""

    app: App
    req: Request
    span: Span
    match: Match

    @overload
    def get[T](self, key: StateKey[T]) -> T | None: ...

    @overload
    def get[T, D](self, key: StateKey[T], default: D) -> T | D: ...

    def get[T, D](self, key: StateKey[T], default: D | None = None) -> T | D | None:
        """Return the value stored for `key`, or `default` when absent."""
        ...

    def set[T](self, key: StateKey[T], value: T) -> None:
        """Store `value` under `key` for the remainder of this request."""
        ...

    def require[T](self, key: StateKey[T]) -> T:
        """Return the value stored for `key`, or raise `StarioRuntime` if absent."""
        ...

    def delete(self, key: StateKey[Any]) -> None:
        """Remove `key` from request state if present (no-op when absent)."""
        ...

    @property
    def disconnect(self) -> asyncio.Future[None]:
        """Completes when this request's client leaves.

        HTTP/1.1: the connection closed. HTTP/2: the stream was reset or the
        connection was lost. ``disconnected`` turns True at the same time.
        """
        ...

    @property
    def disconnected(self) -> bool:
        """``True`` once this request's client left (``w.disconnected`` too).

        HTTP/1.1: the connection closed. HTTP/2: the stream was reset or the
        connection was lost.
        """
        ...

    @property
    def shutting_down(self) -> bool:
        """``True`` when the server is draining this app."""
        ...

    @property
    def closing(self) -> bool:
        """``True`` when handler work should stop (client left or app draining)."""
        ...

    @overload
    def alive(self, source: None = None) -> _Alive[None]: ...

    @overload
    def alive[T](self, source: AsyncIterable[T]) -> _Alive[T]: ...

    def alive[T](
        self,
        source: AsyncIterable[T] | None = None,
    ) -> _Alive[T] | _Alive[None]:
        """Watch client disconnect and app shutdown; cancel this task when either happens.

        Use `async with c.alive(): ...` for scoped work, or
        `async for item in c.alive(source): ...` to stream from `source` until
        disconnect or shutdown. Do not use `async for` without `source`; the
        context-manager form is the supported no-source pattern.

        The `async for` form swallows the disconnect/shutdown cancel only
        while it waits on `source`. If the loop body itself awaits, that
        cancel lands inside the body and propagates. To have it swallowed
        anywhere in the block, wrap the iteration instead:

        ```python
        async with c.alive():
            async for item in source:
                await send(item)
        ```
        """
        ...


class _Alive[T]:
    """Connection lifecycle helper bound to a request context.

    A done-callback on the disconnect/shutdown futures cancels the handler
    task; ``__aexit__`` swallows only that cancel. The bookkeeping mirrors
    ``asyncio.timeout``: ``uncancel()`` below the count recorded at enter
    means the cancel was ours — a foreign cancel raced with ours still
    propagates, and a foreign cancel alone never sets ``expired``.

    ``_armed`` guards the window between a queued ``_fire`` and
    ``remove_done_callback``: callbacks already scheduled via ``call_soon``
    cannot be removed, so a fire after ``__aexit__`` must no-op instead of
    cancelling the task inside its post-scope cleanup.

    With ``source`` set, ``__aiter__`` scopes the cancel to its own ``async
    for`` on the source; a cancel landing in the caller's loop body is not
    ours to swallow. ``async with`` around the source loop covers the body.
    """

    __slots__ = (
        "_armed",
        "_cancelling",
        "_futures",
        "_task",
        "c",
        "expired",
        "source",
    )

    def __init__(self, c: Context, source: AsyncIterable[T] | None = None) -> None:
        self.c = c
        self.source = source
        self.expired = False
        self._task: asyncio.Task[Any] | None = None
        self._futures: tuple[asyncio.Future[None], ...] = ()
        self._armed = False
        self._cancelling = 0

    async def __aiter__(self) -> AsyncIterator[T]:
        if self.source is None:
            raise RuntimeError(
                "Use `async with c.alive():` when not streaming a source."
            )
        async with self:
            async for item in self.source:
                yield item

    def _fire(self, _fut: asyncio.Future[None]) -> None:
        """One-shot: the first completion wins and disarms the rest."""
        if not self._armed:
            return
        self._armed = False
        for fut in self._futures:
            fut.remove_done_callback(self._fire)
        task = self._task
        if (
            task is not None
            and not task.done()
            and task.cancelling() == self._cancelling
        ):
            self.expired = True
            task.cancel()

    async def __aenter__(self) -> _Alive[T]:
        task = asyncio.current_task()
        self._task = task
        loop = task.get_loop() if task is not None else asyncio.get_running_loop()
        # The loop's own shutdown future, not the `app.shutdown` shield: a
        # done-callback cannot cancel it, and each shield would leave a
        # callback on that future until shutdown (one per scope).
        shutdown = self.c.app._future_for(loop)
        self._futures = (self.c.disconnect, shutdown)
        if task is not None:
            self._cancelling = task.cancelling()
        self._armed = True
        for fut in self._futures:
            fut.add_done_callback(self._fire)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object | None,
    ) -> bool:
        if self._armed:
            self._armed = False
            for fut in self._futures:
                fut.remove_done_callback(self._fire)

        if not self.expired:
            return False
        task = self._task
        if task is None:
            return False
        # Always match our cancel() with uncancel(), even if the block caught
        # CancelledError or raised another exception in finally:, so the task's
        # cancelling() count never leaks.
        cancelling = task.uncancel()
        # Swallow only our own cancel: anything left in the count is a request
        # somebody else made — it must propagate.
        return (
            exc_type is not None
            and issubclass(exc_type, asyncio.CancelledError)
            and cancelling <= self._cancelling
        )


type Handler = Callable[[Context, "Writer"], Awaitable[None]]
type Middleware = Callable[[Handler], Handler]
