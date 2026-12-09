"""The 5.8 duration spellings of `stario.datastar`: numbers and tuples.

A number was seconds (SSE `retry=`: milliseconds) and a tuple held the
debounce or throttle flags. Each still works and warns. Removed in 6.0:
delete this file and the imports of it.
"""

import math
from typing import Any

from stario._deprecate import warn_deprecated
from stario.datastar.format import (
    Duration,
    _duration_error,
    duration,
    duration_ms,
)
from stario.exceptions import StarioError


def _legacy_number_text(value: object) -> str | None:
    """A 5.8 number duration as 5.8 wrote it (int: seconds, float: seconds
    in whole milliseconds); None when `value` is not such a number."""
    if type(value) is int and value >= 0:
        return f"{value}s"
    if type(value) is float and math.isfinite(value) and value >= 0:
        return f"{int(value * 1000)}ms"
    return None


def legacy_duration(value: object, name: str) -> str:
    """`duration()` for the 5.8 arguments: a number keeps its 5.8 meaning
    (seconds) and warns with the string to write. Removed in 6.0."""
    if type(value) is str:
        return duration(value, name)
    text = _legacy_number_text(value)
    if text is None:
        raise _duration_error(name, value)
    other = (
        f", or {name}='{value}ms' if you meant milliseconds"
        if type(value) is int
        else ""
    )
    warn_deprecated(
        f"{name}={value!r} is deprecated: a duration is a string with a unit. "
        f"A number is seconds here (as in 5.8), so {name}={value!r} waits "
        f"{text}: write {name}='{text}'{other}. Removed in 6.0."
    )
    return text


def legacy_duration_ms(value: object, name: str) -> int:
    """SSE `retry=`: 5.8 took an int of milliseconds; it still works and
    warns. Removed in 6.0."""
    if type(value) is int:
        warn_deprecated(
            f"{name}={value!r} is deprecated: a duration is a string with a "
            f"unit. Write {name}='{value}ms'. Removed in 6.0."
        )
        return value
    return duration_ms(value, name)


def time_to_string(time: Duration) -> str:
    """`time` checked as a Datastar duration; kept for callers of 5.8."""
    return legacy_duration(time, "time")


def legacy_edges(kind: str, value: tuple[Any, ...], allowed: tuple[str, str]) -> str:
    """5.8 tuple form `("300ms", "leading")`: deprecated, removed in 6.0."""
    replacement = "Debounce" if kind == "debounce" else "Throttle"
    warn_deprecated(
        f"{kind}=(time, flag, ...) tuples are deprecated: write "
        f"{kind}={replacement}('300ms', ...) instead. Removed in 6.0."
    )
    if len(value) not in (2, 3):
        raise StarioError(
            f"Invalid {kind} configuration: {value!r}",
            context={kind: repr(value)},
            help_text=f"Write {kind}='300ms' or {kind}={replacement}('300ms', ...).",
        )
    for flag in value[1:]:
        if flag not in allowed:
            raise StarioError(
                f"Invalid {kind} modifier: {flag!r}",
                context={f"{kind}_modifier": repr(flag)},
                help_text=f"Write {kind}={replacement}('300ms', ...) with booleans.",
            )
    return f"{kind}.{legacy_duration(value[0], kind)}." + ".".join(value[1:])
