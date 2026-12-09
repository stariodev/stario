"""
Telemetry sinks and span types for Stario apps.

Handlers see `Span` on `Context`. Import tracer backends from their modules
when wiring a process:

```python
from stario.telemetry.json import JsonTracer
from stario.telemetry.tty import TTYTracer
from stario.telemetry.noop import NoOpTracer
```

`SqliteTracer` (`stario.telemetry.sqlite`) is deprecated since 5.3 and goes
in 6.0: constructing it warns. Use `JsonTracer` and query its NDJSON file.

`stario.serve` reads `STARIO_TRACER` via `tracer_from_env()` when no
tracer is passed.
"""

from typing import TYPE_CHECKING

from stario._lazy import install

if TYPE_CHECKING:
    from . import (  # noqa: F401  (submodules, as attributes)
        core,
        env,
        formatters,
        noop,
        spans,
    )
    from .core import EventBody, Span, TelemetryStats, Tracer
    from .env import tracer_from_env
    from .spans import NoOpSpan, ProxySpan, RecordedEvent, RecordedLink, RecordingSpan

# Every name loads on first use, and the package imports none of its
# submodules when it loads (see stario._lazy: no import cycle, no deadlock
# between threads).
install(
    globals(),
    {
        "EventBody": "stario.telemetry.core",
        "Span": "stario.telemetry.core",
        "TelemetryStats": "stario.telemetry.core",
        "Tracer": "stario.telemetry.core",
        "tracer_from_env": "stario.telemetry.env",
        "NoOpSpan": "stario.telemetry.spans",
        "ProxySpan": "stario.telemetry.spans",
        "RecordedEvent": "stario.telemetry.spans",
        "RecordedLink": "stario.telemetry.spans",
        "RecordingSpan": "stario.telemetry.spans",
    },
    ("core", "env", "formatters", "noop", "spans"),
)

__all__ = [
    "EventBody",
    "NoOpSpan",
    "ProxySpan",
    "RecordedEvent",
    "RecordedLink",
    "RecordingSpan",
    "Span",
    "TelemetryStats",
    "Tracer",
    "tracer_from_env",
]
