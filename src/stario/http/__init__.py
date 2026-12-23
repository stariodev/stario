"""HTTP stack for Stario apps and servers.

**Address and table** — `Route`, `Match`, and `Router`. `App` subclasses
`Router` and tracks tasks. The protocol runs `find_handler` then the
matched handler as a task.

**Message** — `Request` (read-only `RequestHeaders`), `Writer`, `Headers`,
`ParsedQuery` for one HTTP exchange.

**Process** — `await serve(bootstrap, …)` on a running loop, or
`asyncio.run(stario.serve(bootstrap))` / `uvloop.run(...)`; `ServerConfig`
(also importable from `stario`).
Lower-level embedding imports the submodules:

```python
import asyncio
from stario import serve
from stario.http.bootstrap import bootstrap_run
from stario.http.compression import CompressionConfig
from stario.http.config import RequestPolicy, ServerConfig
from stario.http.redirect import normalized_location
from stario.http.server import Server

config = ServerConfig.from_env()
asyncio.run(serve(bootstrap, config=config))
```

Outside calls live in `stario.http.client` (`Client`, `Transport`).
Filesystem serving lives in `stario.filesystem` (`Files`).
For tests, import `aload_app` from `stario.testing`.
"""

from typing import TYPE_CHECKING

from stario._lazy import install

if TYPE_CHECKING:
    from stario.http.app import App
    from stario.http.bootstrap import AppRun, run_app
    from stario.http.config import ServerConfig
    from stario.http.context import Context, Handler, Match, Middleware, StateKey
    from stario.http.dispatch import (
        RouteEntry,
        Router,
        default_not_found,
        method_not_allowed_handler,
    )
    from stario.http.headers import Headers, RequestHeaders
    from stario.http.middleware import catch_errors, same_origin, security_headers
    from stario.http.query import ParsedQuery
    from stario.http.redirect import normalized_location
    from stario.http.request import ParsedCookies, Request
    from stario.http.route import Route
    from stario.http.writer import Writer

    from . import (  # noqa: F401  (submodules, as attributes)
        app,
        bootstrap,
        client,
        compression,
        config,
        context,
        dispatch,
        drain,
        headers,
        host,
        invoke,
        middleware,
        query,
        redirect,
        request,
        route,
        segment,
        server,
        sharing,
        tls,
        writer,
    )

# Names load on first use, and this package imports none of its submodules
# when it loads: `stario.http.client` is a subpackage, and the client must
# not load the server through this init (see stario._lazy).
install(
    globals(),
    {
        "App": "stario.http.app",
        "AppRun": "stario.http.bootstrap",
        "run_app": "stario.http.bootstrap",
        "ServerConfig": "stario.http.config",
        "Context": "stario.http.context",
        "Handler": "stario.http.context",
        "Match": "stario.http.context",
        "Middleware": "stario.http.context",
        "StateKey": "stario.http.context",
        "RouteEntry": "stario.http.dispatch",
        "Router": "stario.http.dispatch",
        "default_not_found": "stario.http.dispatch",
        "method_not_allowed_handler": "stario.http.dispatch",
        "Headers": "stario.http.headers",
        "RequestHeaders": "stario.http.headers",
        "catch_errors": "stario.http.middleware",
        "same_origin": "stario.http.middleware",
        "security_headers": "stario.http.middleware",
        "ParsedQuery": "stario.http.query",
        "normalized_location": "stario.http.redirect",
        "ParsedCookies": "stario.http.request",
        "Request": "stario.http.request",
        "Route": "stario.http.route",
        "Writer": "stario.http.writer",
    },
    # The submodules that read as attributes, as they did when this init
    # imported them all.
    (
        "app",
        "bootstrap",
        "client",
        "compression",
        "config",
        "context",
        "dispatch",
        "drain",
        "headers",
        "host",
        "invoke",
        "middleware",
        "query",
        "redirect",
        "request",
        "route",
        "segment",
        "server",
        "sharing",
        "tls",
        "writer",
    ),
)


__all__ = [
    "App",
    "AppRun",
    "Context",
    "Handler",
    "Headers",
    "Match",
    "Middleware",
    "ParsedCookies",
    "ParsedQuery",
    "Request",
    "RequestHeaders",
    "Route",
    "RouteEntry",
    "Router",
    "ServerConfig",
    "StateKey",
    "Writer",
    "catch_errors",
    "default_not_found",
    "method_not_allowed_handler",
    "normalized_location",
    "run_app",
    "same_origin",
    "security_headers",
]
