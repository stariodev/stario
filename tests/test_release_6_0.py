"""Regression tests for Stario 6.0 security, concurrency, and API fixes."""

from __future__ import annotations

import asyncio
import json

import pytest

from stario.datastar import data
from stario.datastar.format import signal_attr_key
from stario.exceptions import StarioError
from stario.http.client._dial import H1_ONLY, Destination
from stario.http.client._pool import LoopState
from stario.http.headers import Headers
from stario.relay import Relay
from stario.telemetry.formatters import dumps_json
from stario.telemetry.noop import NoOpTracer
from stario.telemetry.spans import RecordingSpan
from stario.telemetry.tty import _cell_width, _sanitize


def test_signal_attr_key_rejects_injection_and_double_underscore() -> None:
    with pytest.raises(StarioError):
        signal_attr_key("a__b")
    with pytest.raises(StarioError):
        signal_attr_key("x onfocus=alert(1)")
    assert signal_attr_key("myCount") == "my-count"


def test_datastar_modifier_rejects_double_underscore() -> None:
    with pytest.raises(StarioError):
        data.on_intersect("go()", threshold="0.5__evil")


def test_headers_copy_and_merge() -> None:
    h1 = Headers()
    h1.add("x-a", "1")
    h1.add("x-a", "2")
    h1.set("x-b", "3")

    h2 = h1.copy()
    assert h2.getlist("x-a") == ["1", "2"]
    assert h2.get("x-b") == "3"
    h2.set("x-b", "changed")
    assert h1.get("x-b") == "3"

    h3 = Headers()
    h3.set("x-c", "4")
    h3.merge(h1)
    assert h3.getlist("x-a") == ["1", "2"]
    assert h3.get("x-b") == "3"
    assert h3.get("x-c") == "4"


def test_recording_span_exit_always_ends_even_if_str_fails() -> None:
    class _BadExc(Exception):
        def __str__(self) -> str:
            raise RuntimeError("str failed")

    tracer = NoOpTracer()
    span = RecordingSpan.create(tracer, "work")
    with pytest.raises(_BadExc), span:
        raise _BadExc()
    assert span.finished
    assert span.failed


def test_dumps_json_handles_cycles_and_non_str_keys() -> None:
    cyclic: dict[object, object] = {1: "one"}
    cyclic["self"] = cyclic
    parsed = json.loads(dumps_json(cyclic))
    assert parsed["1"] == "one"
    assert parsed["self"] == "<circular>"


async def test_loop_state_close_clears_destinations_and_kinds() -> None:
    loop = asyncio.get_running_loop()
    state = LoopState(
        loop,
        limit=None,
        idle_connection_timeout=30.0,
        max_header_bytes=8192,
        forget=lambda _loop: None,
    )
    key = ("http", "example.com", 80)
    state.destinations[key] = Destination(
        "http", "example.com", 80, None, None, H1_ONLY
    )
    state.kinds[key] = "h1"
    state.close()
    assert state.destinations == {}
    assert state.kinds == {}


async def test_relay_subscription_resets_dropped_on_reentry() -> None:
    relay: Relay[int] = Relay()
    sub = relay.subscribe("room.*", maxsize=1)
    async with sub:
        relay.publish("room.1", 1)
        relay.publish("room.1", 2)
        assert sub.dropped == 1
    async with sub:
        assert sub.dropped == 0


def test_tty_sanitize_and_cell_width_handle_line_seps_and_format_chars() -> None:
    assert _sanitize("a\u2028b\u2029c", multiline=False) == "a\\u2028b\\u2029c"
    assert _cell_width("\u200b") == 0  # ZERO WIDTH SPACE (Cf)
