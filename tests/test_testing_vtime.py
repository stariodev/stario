"""`VirtualTimeLoop`: every loop starts its clock at one value, and adds exactly."""

from __future__ import annotations

from stario.testing import VirtualTimeLoop
from stario.testing.vtime import START


def test_every_loop_starts_at_the_same_time() -> None:
    for _ in range(2):
        loop = VirtualTimeLoop()
        try:
            assert loop.time() == START
        finally:
            loop.close()


def test_a_one_second_tick_stays_exact() -> None:
    """The connection tick, 1 s apart, among other timers: tick 15 is exactly
    15 s after tick 1, so a 15 s deadline fires on it, never a tick late."""
    loop = VirtualTimeLoop()
    loop.idle_grace = 0.001
    ticks: list[float] = []

    def tick() -> None:
        ticks.append(loop.time())
        if len(ticks) < 60:
            loop.call_later(1.0, tick)
        else:
            loop.stop()

    try:
        loop.call_later(1.0, tick)
        for delay in (0.25, 2.5, 14.0, 16.5, 31.75):
            loop.call_later(delay, lambda: None)
        loop.run_forever()
    finally:
        loop.close()
    assert [t - ticks[0] for t in ticks] == [float(n) for n in range(60)]
