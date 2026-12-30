"""No-op telemetry backend for high-throughput or benchmark runs."""

from __future__ import annotations

from types import TracebackType
from typing import Any
from uuid import UUID

from stario_cython.exchange import new_shared

from .core import Attributes, EventBody, Span, TelemetryStats, Tracer


class NoOpSpan:
    """Discards all span data; returned by every `NoOpTracer.create()`."""

    __slots__ = ("id", "parent_id", "trace_id")

    def __init__(self, id: UUID, trace_id: UUID, parent_id: UUID | None) -> None:
        self.id = id
        self.trace_id = trace_id
        self.parent_id = parent_id

    @property
    def tracer(self) -> Tracer:
        return NOOP_TRACER

    def start(self) -> None:
        pass

    def __enter__(self) -> Span:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        pass

    def event(
        self,
        name: str,
        attributes: Attributes | None = None,
        /,
        *,
        body: EventBody = None,
    ) -> None:
        pass

    def exception(
        self,
        exc: BaseException,
        attributes: Attributes | None = None,
        /,
        *,
        body: EventBody = None,
    ) -> None:
        pass

    def attr(self, name: str, value: Any) -> None:
        pass

    def attrs(self, attributes: Attributes) -> None:
        pass

    def __setitem__(self, name: str, value: Any) -> None:
        pass

    def step(self, name: str, attributes: Attributes | None = None, /) -> Span:
        return self

    def new_trace(self, name: str, attributes: Attributes | None = None, /) -> Span:
        return self

    def link(
        self,
        name: str,
        span_id: UUID,
        attributes: Attributes | None = None,
        /,
    ) -> None:
        pass

    def fail(self, message: str) -> None:
        pass

    def rename(self, name: str) -> None:
        pass

    def end(self) -> None:
        pass


_NOOP_SPAN_ID = new_shared(UUID, int=0)
_NOOP_SPAN = new_shared(NoOpSpan, _NOOP_SPAN_ID, _NOOP_SPAN_ID, None)


class NoOpTracer:
    """Tracer that discards all span data and performs no I/O.

    Every `create()` returns one shared `NoOpSpan` (same ids; parenting is a
    no-op). Use for benchmarks or when telemetry must stay out of the hot path.
    `stats()` is always zero.
    """

    __slots__ = ()

    def __enter__(self) -> NoOpTracer:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        pass

    def create(
        self,
        name: str,
        attributes: Attributes | None = None,
        /,
        *,
        parent: Span | None = None,
    ) -> Span:
        return _NOOP_SPAN

    def on_end(self, span: Span) -> None:
        pass

    def stats(self) -> TelemetryStats:
        return TelemetryStats()


NOOP_TRACER = new_shared(NoOpTracer)
