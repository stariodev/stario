"""
HTTP apps as explicit routes + plain HTML trees; wire protocol and rendering stay visible.

The root carries the names a handler file needs:

```python
from stario import App, Context, Route, Span, Writer, h
```

- **Per-handler:** `App`, `Context`, `Writer`, `Route`, `h`, `classes`
- **Markup:** `HtmlElement` (annotations), `SafeString`, `baked`, `render`
- **Control flow:** `RedirectException`, `catch_errors` middleware (`stario.http.middleware`)
- **Bootstrap / filesystem:** `Assets`, `Files`, `Span`
- **Process:** `serve` — async HTTP server; wrap with `asyncio.run` or `uvloop.run`; `ServerConfig`
- **Middleware / realtime:** `Handler`, `Middleware`, `Relay`
- **Types:** `JsonValue`
- **Outside calls:** `Client`, `Transport` (loaded on first use, so
  `import stario` does not load the client)

Other feature areas stay in their modules: `stario.datastar` (`at`, `data`,
`SSE`, `read_signals`, `is_datastar`, `literal`), `stario.markup` (`svg`,
`Attrs`), `stario.cookies`, `stario.forms`, and `stario.http` (`Router`,
`Headers`, `run_app`).

Register endpoints on `App` with `app.add(Route("GET /"), home)`. Scope middleware
with `app.use("/api", mw)` on a path prefix.
"""

from importlib.metadata import version as _package_version
from typing import TYPE_CHECKING

__version__ = _package_version("stario")

from stario.exceptions import RedirectException
from stario.filesystem import Assets, Files
from stario.http.app import App
from stario.http.config import ServerConfig
from stario.http.context import Context, Handler, Match, Middleware
from stario.http.route import Route
from stario.http.server import serve
from stario.http.writer import Writer
from stario.json import JsonValue
from stario.markup import HtmlElement, SafeString, baked, classes, render
from stario.markup import html as h
from stario.relay import Relay
from stario.telemetry import Span

if TYPE_CHECKING:
    from stario.http.client import Client, Transport

# Loaded on first use: a server that never calls out does not import the client.
_LAZY = {"Client": "stario.http.client", "Transport": "stario.http.client"}


def __getattr__(name: str):
    if module := _LAZY.get(name):
        import importlib

        value = getattr(importlib.import_module(module), name)
        globals()[name] = value
        return value
    raise AttributeError(f"module 'stario' has no attribute {name!r}")


__all__ = [
    "App",
    "Assets",
    "Client",
    "Context",
    "Files",
    "Handler",
    "HtmlElement",
    "JsonValue",
    "Match",
    "Middleware",
    "RedirectException",
    "Relay",
    "Route",
    "SafeString",
    "ServerConfig",
    "Span",
    "Transport",
    "Writer",
    "__version__",
    "baked",
    "classes",
    "h",
    "render",
    "serve",
]
