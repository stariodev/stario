"""The 5.8 Datastar spellings still warn with the 5.8 text, at the caller's line.

Messages and results were recorded at 5.9 (cb2ee13) before the shims moved to
`stario.datastar._legacy`.
"""

import warnings
from typing import Any

import pytest

from stario.datastar import data as _data
from stario.datastar import sse as _sse
from stario.datastar._legacy import time_to_string as _time_to_string
from stario.datastar.format import debounce_to_string as _debounce_to_string
from stario.datastar.format import throttle_to_string as _throttle_to_string

# The 5.8 spellings are wrong types on purpose.
data: Any = _data
sse_module: Any = _sse
time_to_string: Any = _time_to_string
debounce_to_string: Any = _debounce_to_string
throttle_to_string: Any = _throttle_to_string

# (call, result, warning messages)
CASES = [
    (
        lambda: data.on("click", "x()", delay=2),
        "Attrs(' data-on:click__delay.2s=\"x()\"')",
        [
            "delay=2 is deprecated: a duration is a string with a unit. A number is seconds here (as in 5.8), so delay=2 waits 2s: write delay='2s', or delay='2ms' if you meant milliseconds. Removed in 6.0."
        ],
    ),
    (
        lambda: data.on("click", "x()", delay=1.5),
        "Attrs(' data-on:click__delay.1500ms=\"x()\"')",
        [
            "delay=1.5 is deprecated: a duration is a string with a unit. A number is seconds here (as in 5.8), so delay=1.5 waits 1500ms: write delay='1500ms'. Removed in 6.0."
        ],
    ),
    (
        lambda: data.on("input", "x()", debounce=1),
        "Attrs(' data-on:input__debounce.1s=\"x()\"')",
        [
            "debounce=1 is deprecated: a duration is a string with a unit. A number is seconds here (as in 5.8), so debounce=1 waits 1s: write debounce='1s', or debounce='1ms' if you meant milliseconds. Removed in 6.0."
        ],
    ),
    (
        lambda: data.on("input", "x()", debounce=0.3),
        "Attrs(' data-on:input__debounce.300ms=\"x()\"')",
        [
            "debounce=0.3 is deprecated: a duration is a string with a unit. A number is seconds here (as in 5.8), so debounce=0.3 waits 300ms: write debounce='300ms'. Removed in 6.0."
        ],
    ),
    (
        lambda: data.on("input", "x()", throttle=1),
        "Attrs(' data-on:input__throttle.1s=\"x()\"')",
        [
            "throttle=1 is deprecated: a duration is a string with a unit. A number is seconds here (as in 5.8), so throttle=1 waits 1s: write throttle='1s', or throttle='1ms' if you meant milliseconds. Removed in 6.0."
        ],
    ),
    (
        lambda: data.on("input", "x()", throttle=0.1),
        "Attrs(' data-on:input__throttle.100ms=\"x()\"')",
        [
            "throttle=0.1 is deprecated: a duration is a string with a unit. A number is seconds here (as in 5.8), so throttle=0.1 waits 100ms: write throttle='100ms'. Removed in 6.0."
        ],
    ),
    (
        lambda: data.on("input", "x()", debounce=("300ms", "leading")),
        "Attrs(' data-on:input__debounce.300ms.leading=\"x()\"')",
        [
            "debounce=(time, flag, ...) tuples are deprecated: write debounce=Debounce('300ms', ...) instead. Removed in 6.0."
        ],
    ),
    (
        lambda: data.on("input", "x()", debounce=(1, "leading", "notrailing")),
        "Attrs(' data-on:input__debounce.1s.leading.notrailing=\"x()\"')",
        [
            "debounce=(time, flag, ...) tuples are deprecated: write debounce=Debounce('300ms', ...) instead. Removed in 6.0.",
            "debounce=1 is deprecated: a duration is a string with a unit. A number is seconds here (as in 5.8), so debounce=1 waits 1s: write debounce='1s', or debounce='1ms' if you meant milliseconds. Removed in 6.0.",
        ],
    ),
    (
        lambda: data.on("input", "x()", throttle=("100ms", "trailing")),
        "Attrs(' data-on:input__throttle.100ms.trailing=\"x()\"')",
        [
            "throttle=(time, flag, ...) tuples are deprecated: write throttle=Throttle('300ms', ...) instead. Removed in 6.0."
        ],
    ),
    (
        lambda: data.init("x()", delay=1),
        "Attrs(' data-init__delay.1s=\"x()\"')",
        [
            "delay=1 is deprecated: a duration is a string with a unit. A number is seconds here (as in 5.8), so delay=1 waits 1s: write delay='1s', or delay='1ms' if you meant milliseconds. Removed in 6.0."
        ],
    ),
    (
        lambda: data.on_interval("x()", duration=2),
        "Attrs(' data-on-interval__duration.2s=\"x()\"')",
        [
            "duration=2 is deprecated: a duration is a string with a unit. A number is seconds here (as in 5.8), so duration=2 waits 2s: write duration='2s', or duration='2ms' if you meant milliseconds. Removed in 6.0."
        ],
    ),
    (
        lambda: sse_module._sse_event_meta(None, 3000),
        "[b'retry: 3000']",
        [
            "retry=3000 is deprecated: a duration is a string with a unit. Write retry='3000ms'. Removed in 6.0."
        ],
    ),
    (
        lambda: time_to_string(3),
        "3s",
        [
            "time=3 is deprecated: a duration is a string with a unit. A number is seconds here (as in 5.8), so time=3 waits 3s: write time='3s', or time='3ms' if you meant milliseconds. Removed in 6.0."
        ],
    ),
    (
        lambda: time_to_string(0.25),
        "250ms",
        [
            "time=0.25 is deprecated: a duration is a string with a unit. A number is seconds here (as in 5.8), so time=0.25 waits 250ms: write time='250ms'. Removed in 6.0."
        ],
    ),
    (
        lambda: debounce_to_string(2),
        "debounce.2s",
        [
            "debounce=2 is deprecated: a duration is a string with a unit. A number is seconds here (as in 5.8), so debounce=2 waits 2s: write debounce='2s', or debounce='2ms' if you meant milliseconds. Removed in 6.0."
        ],
    ),
    (
        lambda: throttle_to_string(0.5),
        "throttle.500ms",
        [
            "throttle=0.5 is deprecated: a duration is a string with a unit. A number is seconds here (as in 5.8), so throttle=0.5 waits 500ms: write throttle='500ms'. Removed in 6.0."
        ],
    ),
]


@pytest.mark.parametrize(("call", "result", "messages"), CASES)
def test_legacy_spelling_warns_with_the_5_8_text(call, result, messages):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        got = call()
    assert str(got) == result
    assert [str(w.message) for w in caught] == messages
    assert {w.filename for w in caught} == {__file__}
    assert all(w.category is DeprecationWarning for w in caught)


def test_time_to_string_stays_importable_from_format():
    from stario.datastar import format as fmt

    assert fmt.time_to_string is _time_to_string
