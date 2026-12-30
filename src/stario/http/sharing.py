"""Whether an object built now is shared by several event loops.

With `STARIO_THREADS=N` bootstrap runs once, on thread 0, and what it builds
is then used by N worker loops at once. The server marks the task that runs
bootstrap startup; a `Client` opened in that task reads the mark and, on a
free-threaded build, makes itself immortal (docs/client-design.md,
section 7).

The mark is precise: it lives in that task's context and names the task, so
another thread, a task that bootstrap starts, and anything built after
startup (in a handler, per request) all read 1.
"""

from __future__ import annotations

from asyncio import current_task
from contextvars import ContextVar, Token
from typing import Any

from stario_cython.exchange import new_shared

# (the bootstrap task, its worker loops) while bootstrap starts.
_mark: ContextVar[tuple[Any, int] | None] = new_shared(
    ContextVar, "stario_bootstrap_loops", default=None
)


def bootstrap_loops() -> int:
    """How many worker loops share what this code builds (1 outside bootstrap startup)."""
    mark = _mark.get()
    if mark is None:
        return 1
    try:
        task = current_task()
    except RuntimeError:  # no running loop here
        return 1
    return mark[1] if task is mark[0] else 1


def mark_bootstrap(loops: int) -> Token[Any]:
    """Mark the running task as bootstrap startup for `loops` worker loops.

    Called by the server in the task that runs bootstrap; pass the token to
    `unmark_bootstrap` when startup ends.
    """
    return _mark.set((current_task(), max(loops, 1)))


def unmark_bootstrap(token: Token[Any] | None) -> None:
    """End the mark `mark_bootstrap` set (a no-op for None)."""
    if token is not None:
        _mark.reset(token)
