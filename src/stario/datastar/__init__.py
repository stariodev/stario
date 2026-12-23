"""Datastar helpers for attributes, actions, tags, signals, and SSE.

Import the default singletons and the classes that build them:

```python
from stario.datastar import (
    SSE,
    Debounce,
    Throttle,
    at,
    data,
    is_datastar,
    literal,
    read_signals,
)
```

`ModuleScript()` loads the Datastar client; `debug_inspector()` shows the
page's live signals while you develop.

`literal()` formats a Python value as a JavaScript literal. `SignalValue`
is the type of a signal value going out.

`at` and `data` are the stock `DatastarActions` / `DatastarAttributes`
instances. Import the classes when you need a separate namespace (tests or
multiple configured builders).
"""

from typing import TYPE_CHECKING

from stario._lazy import install

if TYPE_CHECKING:
    from . import (  # noqa: F401  (submodules, as attributes)
        _jsevents,
        actions,
        attributes,
        debug,
        format,
        pro,
        signals,
        sse,
        tags,
    )
    from .actions import DatastarActions, at
    from .attributes import DatastarAttributes, data
    from .debug import debug_inspector
    from .format import (
        Debounce,
        Duration,
        SignalValue,
        Throttle,
        literal,
    )
    from .signals import FileSignal, is_datastar, read_signals
    from .sse import SSE
    from .tags import DATASTAR_CDN_URL, ModuleScript

# Every name loads on first use, and the package imports none of its
# submodules when it loads (see stario._lazy: no import cycle, no deadlock
# between threads).
install(
    globals(),
    {
        "DatastarActions": "stario.datastar.actions",
        "at": "stario.datastar.actions",
        "DatastarAttributes": "stario.datastar.attributes",
        "data": "stario.datastar.attributes",
        "debug_inspector": "stario.datastar.debug",
        "Debounce": "stario.datastar.format",
        "Duration": "stario.datastar.format",
        "Throttle": "stario.datastar.format",
        "literal": "stario.datastar.format",
        "SignalValue": "stario.datastar.format",
        "FileSignal": "stario.datastar.signals",
        "is_datastar": "stario.datastar.signals",
        "read_signals": "stario.datastar.signals",
        "SSE": "stario.datastar.sse",
        "DATASTAR_CDN_URL": "stario.datastar.tags",
        "ModuleScript": "stario.datastar.tags",
    },
    (
        "_jsevents",
        "actions",
        "attributes",
        "debug",
        "format",
        "pro",
        "signals",
        "sse",
        "tags",
    ),
)

__all__ = [
    "DATASTAR_CDN_URL",
    "SSE",
    "DatastarActions",
    "DatastarAttributes",
    "Debounce",
    "Duration",
    "FileSignal",
    "ModuleScript",
    "SignalValue",
    "Throttle",
    "at",
    "data",
    "debug_inspector",
    "is_datastar",
    "literal",
    "pro",
    "read_signals",
]
