"""
HTTP apps as explicit routes + plain HTML trees; wire protocol and rendering stay visible.

The root carries the names a handler file needs:

```python
from stario import App, Context, Route, Span, Writer, h
```

- **Per-handler:** `App`, `Context`, `Writer`, `Route`, `Match`, `StateKey`, `read_json`, `h`, `classes`
- **Routing / inspection:** `RouteEntry`, `Handler`, `Middleware`
- **Markup:** `HtmlElement` (annotations), `SafeString`, `baked`, `render`
- **Error mapping:** `catch_errors` middleware (`stario.http.middleware`)
- **Bootstrap / filesystem:** `Assets`, `Files`, `Span`
- **Process:** `serve` — async HTTP server; wrap with `asyncio.run` or `uvloop.run`; `ServerConfig`
- **Realtime:** `Relay`
- **Types:** `JsonValue`
- **Outside calls:** `Client`, `Transport`

Every name here loads on first use: `import stario` loads nothing else, a
server does not import the client, and the client does not import the
server.

Other feature areas stay in their modules: `stario.datastar` (`at`, `data`,
`SSE`, `read_signals`, `is_datastar`, `literal`), `stario.markup` (`svg`,
`Attrs`), `stario.cookies`, `stario.forms`, and `stario.http` (`Router`,
`Headers`, `run_app`).

Register endpoints on `App` with `app.add(Route("GET /"), home)`. Attach global
middleware with `app.use(mw)` and group routes explicitly with
`with app.group(mw):`.
"""

# Type-checker declarations live in `__init__.pyi` so `import stario` does not
# import `typing` (~0.46 MB traced on Python 3.14).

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
# imports nothing from the package; the first name loads through
# `stario._lazy.load`.
_LAZY = {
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
    "StateKey": ("stario.http.context", "StateKey"),
    "RouteEntry": ("stario.http.dispatch", "RouteEntry"),
    "Route": ("stario.http.route", "Route"),
    "serve": ("stario.http.server", "serve"),
    "Writer": ("stario.http.writer", "Writer"),
    "JsonValue": ("stario.json", "JsonValue"),
    "read_json": ("stario.json", "read_json"),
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


def __getattr__(name: str):
    try:
        module, attribute = _LAZY[name]
    except KeyError:
        raise AttributeError(f"module 'stario' has no attribute {name!r}") from None
    # Imported here, at the first name, not when stario loads.
    from stario._lazy import load

    value = load("stario", name, module, attribute)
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
    "Relay",
    "Route",
    "RouteEntry",
    "SafeString",
    "ServerConfig",
    "Span",
    "StateKey",
    "Transport",
    "Writer",
    "__version__",
    "baked",
    "classes",
    "h",
    "read_json",
    "render",
    "serve",
]
