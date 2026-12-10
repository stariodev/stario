"""HTTP testing: the production protocol on an in-memory connection, no port.

`TestClient` is a `stario.Client` whose transport is the app
(`AppTransport`): the client's HTTP/1.1 writer and parser (HTTP/2 with
`TestClient(http2=True)`) on one end, the same `HttpProtocol` that
`serve()` runs on the other. Routing, target
validation (308 / 400), framing, compression, the request span,
`c.disconnect`: all production code.

Public surface: `TestClient`, `TestResponse`, `TestStreamResponse`,
`TestTracer`, `aload_app` (bootstrap loading for integration tests),
`VirtualTimeLoop` (an event loop whose clock jumps over timer waits), and
`check_pages` / `check_page` (every HTML page checked for 5xx, broken links
and duplicate ids).
Tests need an async runner (for example pytest-asyncio).

The 5.9 modules `cookies`, `encode`, `request`, `types` and `wire` still
import, warn, and are removed in 6.0.
"""

from typing import TYPE_CHECKING

from stario._lazy import install

if TYPE_CHECKING:
    from stario.testing.client import TestClient
    from stario.testing.load import aload_app
    from stario.testing.pages import HtmlPage, PageProblems, check_page, check_pages
    from stario.testing.response import TestResponse, TestStreamResponse
    from stario.testing.tracer import TestTracer
    from stario.testing.vtime import VirtualTimeLoop

    from . import (  # noqa: F401  (submodules, as attributes)
        client,
        cookies,
        encode,
        load,
        models,
        pages,
        request,
        response,
        tracer,
        types,
        vtime,
        wire,
    )

# Every name loads on first use, and the package imports none of its
# submodules when it loads (see stario._lazy: no import cycle, no deadlock
# between threads).
install(
    globals(),
    {
        "TestClient": "stario.testing.client",
        "aload_app": "stario.testing.load",
        "HtmlPage": "stario.testing.pages",
        "PageProblems": "stario.testing.pages",
        "check_page": "stario.testing.pages",
        "check_pages": "stario.testing.pages",
        "TestResponse": "stario.testing.response",
        "TestStreamResponse": "stario.testing.response",
        "TestTracer": "stario.testing.tracer",
        "VirtualTimeLoop": "stario.testing.vtime",
    },
    # The submodules that read as attributes, as they did in 5.9 (its init
    # imported them all through `client`). `cookies`, `encode`, `request`,
    # `types` and `wire` warn when they load: they are deprecated.
    (
        "client",
        "cookies",
        "encode",
        "load",
        "models",
        "pages",
        "request",
        "response",
        "tracer",
        "types",
        "vtime",
        "wire",
    ),
)

__all__ = [
    "HtmlPage",
    "PageProblems",
    "TestClient",
    "TestResponse",
    "TestStreamResponse",
    "TestTracer",
    "VirtualTimeLoop",
    "aload_app",
    "check_page",
    "check_pages",
]
