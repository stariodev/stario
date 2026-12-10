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
- **Outside calls:** `Client`, `Transport`

Every name here loads on first use: `import stario` loads nothing else, a
server does not import the client, and the client does not import the
server.

Other feature areas stay in their modules: `stario.datastar` (`at`, `data`,
`SSE`, `read_signals`, `is_datastar`, `literal`), `stario.markup` (`svg`,
`Attrs`), `stario.cookies`, `stario.forms`, and `stario.http` (`Router`,
`Headers`, `run_app`).

Register endpoints on `App` with `app.add(Route("GET /"), home)`. Scope middleware
with `app.use("/api", mw)` on a path prefix.
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from stario.exceptions import RedirectException
    from stario.filesystem import Assets, Files
    from stario.http.app import App
    from stario.http.client import Client, Transport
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

    from . import (  # noqa: F401  (submodules, as attributes)
        _env,
        exceptions,
        filesystem,
        http,
        json,
        markup,
        relay,
        telemetry,
    )


# -- the version --------------------------------------------------------------
# Read from the installed metadata when stario is imported, as before, but
# without `importlib.metadata`: it imports `email`, `zipfile`, `pathlib` and
# more, about 3.5 MB in every process. This walks `sys.path` in order, as
# `importlib.metadata` does, and falls back to it for anything unusual (a
# zipped path entry, a file without the line), so an install with no
# metadata still fails here, at import. Defined in this file, not a
# submodule: this init imports none of stario's modules (see stario._lazy).


def _installed_version() -> str:
    import os
    import sys

    for entry in sys.path:
        try:
            names = os.listdir(entry or ".")
        except OSError:
            continue
        for name in names:
            if name.endswith(".dist-info"):
                project, _, _ = name[:-10].rpartition("-")
                file = "METADATA"
            elif name.endswith(".egg-info"):
                project = name[:-9].partition("-")[0]
                file = "PKG-INFO"
            else:
                continue
            if project.lower().replace("-", "_").replace(".", "_") != "stario":
                continue
            # The first stario metadata on the path is the one in use.
            try:
                with open(
                    os.path.join(entry or ".", name, file), encoding="utf-8"
                ) as f:
                    for line in f:
                        if line.startswith("Version:") and line[8:].strip():
                            return line[8:].strip()
                        if not line.strip():  # end of the header block
                            break
            except OSError:
                pass
            break
        else:
            continue
        break
    from importlib.metadata import version  # anything unusual

    return version("stario")


__version__: str = _installed_version()
del _installed_version


# -- every other name ---------------------------------------------------------
# Each loads on first use, so a process pays only for what it touches: a
# server that never calls out does not import the client, and the client does
# not import the server. A name is looked up once, then cached here. The same
# rules as `stario._lazy.install`, written out here so that this init
# imports nothing from the package.
_LAZY = {
    "RedirectException": ("stario.exceptions", "RedirectException"),
    "Assets": ("stario.filesystem", "Assets"),
    "Files": ("stario.filesystem", "Files"),
    "App": ("stario.http.app", "App"),
    "Client": ("stario.http.client", "Client"),
    "Transport": ("stario.http.client", "Transport"),
    "ServerConfig": ("stario.http.config", "ServerConfig"),
    "Context": ("stario.http.context", "Context"),
    "Handler": ("stario.http.context", "Handler"),
    "Match": ("stario.http.context", "Match"),
    "Middleware": ("stario.http.context", "Middleware"),
    "Route": ("stario.http.route", "Route"),
    "serve": ("stario.http.server", "serve"),
    "Writer": ("stario.http.writer", "Writer"),
    "JsonValue": ("stario.json", "JsonValue"),
    "HtmlElement": ("stario.markup", "HtmlElement"),
    "SafeString": ("stario.markup", "SafeString"),
    "baked": ("stario.markup", "baked"),
    "classes": ("stario.markup", "classes"),
    "render": ("stario.markup", "render"),
    "h": ("stario.markup.html", None),
    "Relay": ("stario.relay", "Relay"),
    "Span": ("stario.telemetry", "Span"),
}
# The submodules that `import stario` loaded before every name became lazy,
# so `import stario; stario.http.Router` keeps working.
for _sub in (
    "_env",
    "exceptions",
    "filesystem",
    "http",
    "json",
    "markup",
    "relay",
    "telemetry",
):
    _LAZY[_sub] = (f"stario.{_sub}", None)
del _sub


if not TYPE_CHECKING:  # type checkers read the names above, not this

    def __getattr__(name: str):
        try:
            module, attribute = _LAZY[name]
        except KeyError:
            raise AttributeError(f"module 'stario' has no attribute {name!r}") from None
        from importlib import import_module

        try:
            value = import_module(module)
        except AttributeError as exc:  # not a missing name: say so
            raise ImportError(
                f"importing {module} for stario.{name} failed: {exc!r}",
                name=module,
            ) from exc
        if attribute is not None:
            value = getattr(value, attribute)
        globals()[name] = value
        return value


def __dir__() -> list[str]:
    return sorted({*globals(), *_LAZY})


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
