"""Shared formatting and JSON encoding for telemetry sinks.

Tracebacks hide Stario framework frames so application errors stay readable.
Span attributes are encoded with `dumps_json` (`default=str` for unknown
types); event bodies are stricter — see `serialize_event_body`.
"""

import json as json_module
import math
import os
from functools import lru_cache
from types import TracebackType
from typing import Any, cast

from stario.json import dumps as json_dumps

from .core import EventBody


@lru_cache(maxsize=1)
def _stario_install_root() -> str | None:
    import stario

    stario_file = getattr(stario, "__file__", None)
    if not stario_file:
        return None
    return os.path.dirname(os.path.realpath(stario_file))


@lru_cache(maxsize=4096)
def _should_hide_frame(filename: str) -> bool:
    if filename.startswith("<"):
        return True
    root = _stario_install_root()
    if root is None:
        return False
    try:
        resolved = os.path.realpath(filename)
    except OSError:
        return False
    try:
        return os.path.commonpath((resolved, root)) == root
    except ValueError:
        return False


def _walk_tb_application_frames(tb: TracebackType | None):
    while tb is not None:
        fn = tb.tb_frame.f_code.co_filename
        if not _should_hide_frame(fn):
            yield tb.tb_frame, tb.tb_lineno
        tb = tb.tb_next


def _format_single_exception(exc: BaseException) -> str:
    from traceback import StackSummary, format_exception_only, format_list

    tb = exc.__traceback__
    if tb is None:
        return "".join(format_exception_only(type(exc), exc))
    w = tb
    while w is not None:
        if not _should_hide_frame(w.tb_frame.f_code.co_filename):
            break
        w = w.tb_next
    else:
        return "".join(format_exception_only(type(exc), exc))
    stack = StackSummary.extract(_walk_tb_application_frames(tb))
    parts: list[str] = []
    if stack:
        parts.append("Traceback (most recent call last):\n")
        parts.extend(format_list(stack))
    parts.extend(format_exception_only(type(exc), exc))
    return "".join(parts)


def format_exception_for_telemetry(exc: BaseException) -> str:
    """Format `exc` (and its cause/context chain) while hiding Stario frames."""
    chain: list[tuple[BaseException, str | None]] = []
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        cause = cur.__cause__
        if cause is not None:
            chain.append(
                (
                    cur,
                    "\nThe above exception was the direct cause "
                    "of the following exception:\n\n",
                )
            )
            cur = cause
        elif cur.__context__ is not None and not cur.__suppress_context__:
            chain.append(
                (
                    cur,
                    "\nDuring handling of the above exception, "
                    "another exception occurred:\n\n",
                )
            )
            cur = cur.__context__
        else:
            chain.append((cur, None))
            break

    if len(chain) == 1:
        return _format_single_exception(exc)

    parts: list[str] = []
    for item, sep in reversed(chain):
        parts.append(_format_single_exception(item))
        if sep is not None:
            parts.append(sep)
    return "".join(parts)


def _finite_safe(value: Any, seen: set[int] | None = None) -> Any:
    """Stringify non-finite floats, non-str dict keys, and cycles safely."""
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, dict):
        obj_id = id(value)
        if seen is None:
            seen = set()
        if obj_id in seen:
            return "<circular>"
        seen.add(obj_id)
        try:
            return {
                (k if type(k) is str else str(k)): _finite_safe(v, seen)
                for k, v in cast(dict[Any, Any], value).items()
            }
        finally:
            seen.discard(obj_id)
    if isinstance(value, (list, tuple)):
        obj_id = id(value)
        if seen is None:
            seen = set()
        if obj_id in seen:
            return "<circular>"
        seen.add(obj_id)
        try:
            return [
                _finite_safe(v, seen) for v in cast(list[Any] | tuple[Any, ...], value)
            ]
        finally:
            seen.discard(obj_id)
    return value


def dumps_json(value: Any) -> str:
    """Compact JSON for span export; unknown value types become strings."""
    try:
        return json_dumps(value)
    except TypeError, ValueError:
        return json_module.dumps(
            _finite_safe(value),
            allow_nan=False,
            default=str,
            ensure_ascii=False,
            separators=(",", ":"),
        )


def serialize_event_body(body: EventBody) -> str | None:
    """Normalize an event body for storage.

    Event attributes carry structured data. Bodies are for human-readable
    diagnostics and tracebacks — arbitrary objects are rejected instead of
    being implicitly stringified.
    """
    if body is None:
        return None
    value: object = body
    if isinstance(value, BaseException):
        return format_exception_for_telemetry(value)
    if type(value) is str:
        return value
    raise TypeError(
        "Telemetry event body must be str, BaseException, or None; "
        "put structured data in attributes."
    )
