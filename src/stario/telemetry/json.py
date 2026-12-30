"""Emits finished spans as newline-delimited JSON for log pipelines and collectors."""

from __future__ import annotations

import json as json_module
import math
import os
import re
import sys
import threading
import time
from json.encoder import encode_basestring
from typing import Any, TextIO, cast

from stario._env import env_float, env_int, env_optional_str
from stario.json import _is_stdlib_codec

from .core import Attributes, Span, TelemetryStats, Tracer
from .formatters import dumps_json
from .spans import RecordingSpan

_DEFAULT_FLUSH_INTERVAL = 0.125
_DEFAULT_MAX_PENDING_SPANS = 65536
_DEFAULT_MAX_BATCH_SPANS = 512
_DROP_REPORT_INTERVAL_NS = 1_000_000_000
_WRITER_JOIN_TIMEOUT_S = 5.0


def _serialize_span(span: RecordingSpan) -> dict[str, Any]:
    """Serialize one finished span."""
    start_ns = span.start_ns
    end_ns = span.end_ns
    if start_ns is None or end_ns is None:
        raise RuntimeError("JsonTracer can only serialize finished spans")
    span_id = str(span.id)
    # A root's trace id is its own id object; format it once.
    trace_id = span_id if span.trace_id is span.id else str(span.trace_id)
    error = span.error
    result: dict[str, Any] = {
        "span_id": span_id,
        "trace_id": trace_id,
        "name": span.name,
        "start_ns": start_ns,
        "end_ns": end_ns,
        "duration_ns": end_ns - start_ns,
        "status": "ok" if error is None else "error",
    }

    if span.parent_id is not None:
        result["parent_id"] = str(span.parent_id)

    if error is not None:
        result["error"] = error

    if span.attributes:
        result["attributes"] = span.attributes

    if span.events:
        events: list[dict[str, Any]] = []
        for event in span.events:
            ev: dict[str, Any] = {
                "time_ns": event.time_ns,
                "name": event.name,
            }
            if event.attributes:
                ev["attributes"] = event.attributes
            if event.body is not None:
                ev["body"] = event.body
            events.append(ev)
        result["events"] = events

    if span.links:
        links: list[dict[str, Any]] = []
        for link in span.links:
            item: dict[str, Any] = {
                "name": link.name,
                "span_id": str(link.span_id),
            }
            if link.attributes:
                item["attributes"] = link.attributes
            links.append(item)
        result["links"] = links

    return result


_NON_ASCII_RE = re.compile(r"[^\x00-\x7f]")


def _escape_non_ascii_json(match: re.Match[str]) -> str:
    code = ord(match.group(0))
    if code <= 0xFFFF:
        return f"\\u{code:04x}"
    code -= 0x10000
    return f"\\u{0xD800 | (code >> 10):04x}\\u{0xDC00 | (code & 0x3FF):04x}"


def _to_ascii_json(line: str) -> str:
    """Escape non-ASCII characters and lone surrogates as valid JSON \\uXXXX escapes."""
    return _NON_ASCII_RE.sub(_escape_non_ascii_json, line)


def _stdlib_codec() -> bool:
    """True while `stario.json` encodes with its standard-library default."""
    return _is_stdlib_codec()


def _fast_line(
    span: RecordingSpan,
    encode_attrs: Any,
) -> str | None:
    """`dumps_json(_serialize_span(span))` for the common span, or None.

    Only valid with the standard-library codec. The fixed fields are
    formatted directly (exact `str` / `int` only, so the text is what the
    encoder would write) and only `attributes` goes through the encoder:
    about half the cost on the writer thread. Spans with events or links,
    or anything unusual, take the general path.
    """
    start_ns = span.start_ns
    end_ns = span.end_ns
    name = span.name
    error = span.error
    if (
        type(start_ns) is not int
        or type(end_ns) is not int
        or type(name) is not str
        or span.events
        or span.links
        or (error is not None and type(error) is not str)
    ):
        return None
    span_id = str(span.id)
    trace_id = span_id if span.trace_id is span.id else str(span.trace_id)
    line = (
        f'{{"span_id":"{span_id}","trace_id":"{trace_id}",'
        f'"name":{encode_basestring(name)},"start_ns":{start_ns},'
        f'"end_ns":{end_ns},"duration_ns":{end_ns - start_ns},'
        f'"status":"{"ok" if error is None else "error"}"'
    )
    if span.parent_id is not None:
        line += f',"parent_id":"{span.parent_id}"'
    if error is not None:
        line += f',"error":{encode_basestring(error)}'
    if span.attributes:
        try:
            attrs_json = encode_attrs(span.attributes)
        except TypeError, ValueError:
            attrs_json = dumps_json(span.attributes)
        line += f',"attributes":{attrs_json}'
    return line + "}"


class JsonTracer:
    """NDJSON span sink writing one JSON object per line.

    Enter before `create()`. A background thread batches finished spans;
    `flush_each` controls whether each batch flushes the output stream.
    Overflow drops spans and increments `stats().dropped_spans`.

    Spans go to `output`, or stdout when it is omitted. `path` names an
    NDJSON file instead: it opens in append mode on enter — missing parent
    directories are created — and the tracer flushes and closes it on exit.
    `output` and `path` cannot both be given.
    """

    __slots__ = (
        "_control_lock",
        "_drop_reported_at_ns",
        "_dropped_spans",
        "_dropped_unreported",
        "_error_reported_at_ns",
        "_flush_each",
        "_flush_interval",
        "_last_writer_error",
        "_last_writer_error_at_ns",
        "_max_batch_spans",
        "_max_pending_spans",
        "_metrics_lock",
        "_output",
        "_path",
        "_pending",
        "_pending_lock",
        "_running",
        "_serialization_error_count",
        "_stop_requested",
        "_thread",
        "_wake",
        "_wake_batch_spans",
        "_writer_encoder",
        "_writer_error_count",
    )

    def __init__(
        self,
        output: TextIO | None = None,
        *,
        path: str | os.PathLike[str] | None = None,
        flush_each: bool = True,
        flush_interval: float = _DEFAULT_FLUSH_INTERVAL,
        max_pending_spans: int = _DEFAULT_MAX_PENDING_SPANS,
        max_batch_spans: int = _DEFAULT_MAX_BATCH_SPANS,
    ) -> None:
        if output is not None and path is not None:
            raise ValueError("JsonTracer takes output or path, not both")
        if not (math.isfinite(flush_interval) and flush_interval > 0):
            raise ValueError("flush_interval must be a finite number greater than zero")
        if max_pending_spans <= 0:
            raise ValueError("max_pending_spans must be greater than zero")
        if max_batch_spans <= 0:
            raise ValueError("max_batch_spans must be greater than zero")

        self._control_lock = threading.Lock()
        self._flush_interval = flush_interval
        self._max_pending_spans = max_pending_spans
        self._max_batch_spans = min(max_batch_spans, max_pending_spans)
        self._wake_batch_spans = self._max_batch_spans
        # A plain list under a plain lock: wholesale swap avoids copying on take.
        self._pending: list[RecordingSpan] = []
        self._pending_lock = threading.Lock()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._running = False
        self._stop_requested = False
        self._metrics_lock = threading.Lock()
        self._dropped_spans = 0
        self._dropped_unreported = 0
        self._drop_reported_at_ns: int | None = None
        self._error_reported_at_ns: int | None = None
        self._serialization_error_count = 0
        self._writer_error_count = 0
        self._last_writer_error: str | None = None
        self._last_writer_error_at_ns: int | None = None
        self._path: str | None = os.fspath(path) if path is not None else None
        self._output: TextIO = output if output is not None else sys.stdout
        self._flush_each = flush_each
        # Owned exclusively by the single writer thread (and final exit drain),
        # so free-threaded 3.14t avoids allocating a fresh JSONEncoder per span.
        self._writer_encoder = json_module.JSONEncoder(
            allow_nan=False, ensure_ascii=False, separators=(",", ":")
        ).encode

    def __enter__(self) -> JsonTracer:
        self._start_writer()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: Any,
    ) -> None:
        drained = self._stop_writer()
        if drained:
            try:
                self._output.flush()
            except Exception as exc:
                self._record_writer_error(exc)
                self._emit_stderr(
                    f"json tracer flush error: {type(exc).__name__}: {exc}"
                )
            if self._path is not None:
                try:
                    self._output.close()
                except Exception as exc:
                    self._record_writer_error(exc)
                    self._emit_stderr(
                        f"json tracer close error: {type(exc).__name__}: {exc}"
                    )

    def stats(self) -> TelemetryStats:
        with self._metrics_lock:
            return TelemetryStats(
                dropped_spans=self._dropped_spans,
                serialization_error_count=self._serialization_error_count,
                writer_error_count=self._writer_error_count,
                last_writer_error=self._last_writer_error,
                last_writer_error_at_ns=self._last_writer_error_at_ns,
            )

    def create(
        self,
        name: str,
        attributes: Attributes | None = None,
        /,
        *,
        parent: Span | None = None,
    ) -> RecordingSpan:
        if not self._running or self._stop_requested:
            raise RuntimeError("JsonTracer must be entered before creating spans.")
        return RecordingSpan.create(
            cast(Tracer, self),
            name,
            attributes,
            parent=parent,
        )

    def on_end(self, span: Span) -> None:
        span = cast(RecordingSpan, span)
        if not self._running or not self._enqueue_finished(span):
            self._record_dropped_spans(1)
            self._emit_stderr(
                f"json tracer dropped finished span while stopped: "
                f"{span.id} ({span.name!r})"
            )

    def _start_writer(self) -> None:
        with self._control_lock:
            if self._running:
                return
            if self._path is not None:
                parent = os.path.dirname(self._path)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                self._output = open(  # noqa: SIM115
                    self._path, "a", encoding="utf-8", newline="\n"
                )
            self._wake.clear()
            with self._pending_lock:
                self._stop_requested = False
                self._running = True
            self._thread = threading.Thread(
                target=self._writer_loop,
                name="stario-json-tracer",
                daemon=True,
            )
            self._thread.start()

    def _stop_writer(self) -> bool:
        with self._control_lock:
            thread = self._thread
            if thread is None:
                return False
            self._thread = None
            self._stop_requested = True
            self._wake.set()
        # Spans still queue while the writer finishes: its last pass and the
        # drain below take them. Only spans ending after that are dropped.
        thread.join(_WRITER_JOIN_TIMEOUT_S)
        with self._control_lock, self._pending_lock:
            self._running = False
            pending = self._pending
            if pending:
                self._pending = []
        if thread.is_alive():
            if pending:
                self._record_dropped_spans(len(pending))
            self._emit_stderr(
                "json tracer writer thread did not stop within "
                f"{_WRITER_JOIN_TIMEOUT_S:g}s"
            )
            return False
        if pending:
            self._write_batches_safe(pending)
        return True

    def _writer_loop(self) -> None:
        while True:
            self._wake.wait(self._flush_interval)
            self._wake.clear()

            pending = self._take_pending()
            if pending:
                self._write_batches_safe(pending)

            if self._stop_requested:
                pending = self._take_pending()
                if pending:
                    self._write_batches_safe(pending)
                return

    def _enqueue_finished(self, span: RecordingSpan) -> bool:
        with self._pending_lock:
            if not self._running:
                return False
            pending = self._pending
            size = len(pending)
            if size < self._max_pending_spans:
                pending.append(span)
                size += 1
            else:
                size = -1
        wake = self._wake
        if size < 0:
            self._report_dropped(span)
            wake.set()
            return True
        # Event.set takes a Condition; skip it while the writer is already
        # signalled (it clears the flag before taking the batch).
        if size >= self._wake_batch_spans and not wake.is_set():
            wake.set()
        return True

    def _take_pending(self) -> list[RecordingSpan]:
        with self._pending_lock:
            pending = self._pending
            if not pending:
                return pending
            self._pending = []
        return pending

    def _report_dropped(self, span: RecordingSpan) -> None:
        """Count a span the full queue dropped; say so at most once a second."""
        now = time.monotonic_ns()
        with self._metrics_lock:
            self._dropped_spans += 1
            self._dropped_unreported += 1
            last = self._drop_reported_at_ns
            if last is not None and now - last < _DROP_REPORT_INTERVAL_NS:
                return
            count = self._dropped_unreported
            self._dropped_unreported = 0
            self._drop_reported_at_ns = now
        self._emit_stderr(
            f"json tracer pending queue full "
            f"(max={self._max_pending_spans}); dropped {count} finished "
            f"span{'' if count == 1 else 's'} since the last report, "
            f"latest {span.id} ({span.name!r})"
        )

    def _record_dropped_spans(self, count: int) -> None:
        if count <= 0:
            return
        with self._metrics_lock:
            self._dropped_spans += count

    def _record_writer_error(self, exc: Exception) -> None:
        with self._metrics_lock:
            self._writer_error_count += 1
            self._last_writer_error = f"{type(exc).__name__}: {exc}"
            self._last_writer_error_at_ns = time.time_ns()

    def _record_serialization_error(self) -> None:
        with self._metrics_lock:
            self._serialization_error_count += 1

    def _emit_stderr(self, message: str) -> None:
        try:
            sys.stderr.write(f"[stario] {message}\n")
            sys.stderr.flush()
        except Exception:
            pass

    def _emit_stderr_rate_limited(self, message: str) -> None:
        now = time.monotonic_ns()
        with self._metrics_lock:
            last = self._error_reported_at_ns
            if last is not None and now - last < _DROP_REPORT_INTERVAL_NS:
                return
            self._error_reported_at_ns = now
        self._emit_stderr(message)

    def _write_batches_safe(self, spans: list[RecordingSpan]) -> None:
        step = self._max_batch_spans
        for start in range(0, len(spans), step):
            batch = spans[start : start + step]
            try:
                self._write_batch(batch)
            except Exception as exc:
                self._record_writer_error(exc)
                remaining = len(spans) - start
                self._record_dropped_spans(remaining)
                self._emit_stderr_rate_limited(
                    f"json tracer write error for {remaining} finished spans: "
                    f"{type(exc).__name__}: {exc}"
                )
                return

    def _write_batch(self, spans: list[RecordingSpan]) -> None:
        """Serialize and write one finished batch."""
        lines: list[str] = []
        fast = _stdlib_codec()
        encode_attrs = self._writer_encoder
        for span in spans:
            try:
                line = _fast_line(span, encode_attrs) if fast else None
                if line is None:
                    line = dumps_json(_serialize_span(span))
                lines.append(line)
            except Exception as exc:
                self._record_serialization_error()
                self._emit_stderr_rate_limited(
                    "json tracer serialization error for span "
                    f"{span.id} ({span.name!r}); "
                    f"span omitted: {type(exc).__name__}: {exc}"
                )
                continue

        if not lines:
            return

        payload = "\n".join(lines) + "\n"
        try:
            self._output.write(payload)
        except UnicodeEncodeError:
            # Non-UTF-8 stream (ASCII/cp1252) or a lone surrogate in one span
            # must not drop the batch: retry per line as pure-ASCII JSON.
            for line in lines:
                try:
                    self._output.write(line + "\n")
                except UnicodeEncodeError:
                    self._output.write(_to_ascii_json(line) + "\n")
        if self._flush_each:
            self._output.flush()

    @classmethod
    def from_env(cls) -> JsonTracer:
        """Build a `JsonTracer` from `STARIO_TRACERS_JSON*` environment variables.

        `STARIO_TRACERS_JSON` names the NDJSON file; unset or empty writes to
        stdout.
        """
        return cls(
            path=env_optional_str("STARIO_TRACERS_JSON"),
            flush_interval=env_float(
                "STARIO_TRACERS_JSON_FLUSH_INTERVAL", _DEFAULT_FLUSH_INTERVAL
            ),
            max_pending_spans=env_int(
                "STARIO_TRACERS_JSON_MAX_PENDING_SPANS", _DEFAULT_MAX_PENDING_SPANS
            ),
            max_batch_spans=env_int(
                "STARIO_TRACERS_JSON_MAX_BATCH_SPANS", _DEFAULT_MAX_BATCH_SPANS
            ),
        )
