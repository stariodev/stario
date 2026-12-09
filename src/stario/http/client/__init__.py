"""Stario's HTTP client: one HTTP core, speaking both ways.

`Client` is policy (base URL, headers, deadlines, redirects, cookies,
limits); a transport is connections. Every method ends in `client.send`,
which runs the request through `ClientMiddleware` to the transport, a
`Send`: request in, response out.

```python
from stario import Client

async with Client(base_url="https://api.example.com") as api:
    response = await api.get("/books", params={"q": "dune"})
```

`AppTransport(app)` puts a Stario app at the other end, in memory: a fake
outside service is an app with handlers. `TestClient` is a `Client` on it.
"""

from typing import TYPE_CHECKING

from stario._lazy import install

if TYPE_CHECKING:
    from stario.http.client.app import AppTransport
    from stario.http.client.client import Client, bearer
    from stario.http.client.cookies import CookieJar
    from stario.http.client.errors import (
        ClientError,
        ConnectError,
        ForeignLoopError,
        ProtocolError,
        ResponseTooLarge,
    )
    from stario.http.client.models import Request, Response, StatusError
    from stario.http.client.transport import (
        ClientMiddleware,
        Send,
        Transport,
        tls_context,
    )

    from . import (  # noqa: F401  (submodules, as attributes)
        app,
        client,
        cookies,
        dial,
        encode,
        errors,
        h1,
        h2,
        models,
        pool,
        proxy,
        transport,
        types,
    )

# Names load on first use, and this package imports none of its submodules
# when it loads (see stario._lazy). The in-memory transport runs a Stario
# app, so it loads the server: a process that only calls out never reads it.
install(
    globals(),
    {
        "AppTransport": "stario.http.client.app",
        "Client": "stario.http.client.client",
        "bearer": "stario.http.client.client",
        "CookieJar": "stario.http.client.cookies",
        "ClientError": "stario.http.client.errors",
        "ConnectError": "stario.http.client.errors",
        "ForeignLoopError": "stario.http.client.errors",
        "ProtocolError": "stario.http.client.errors",
        "ResponseTooLarge": "stario.http.client.errors",
        "Request": "stario.http.client.models",
        "Response": "stario.http.client.models",
        "StatusError": "stario.http.client.models",
        "ClientMiddleware": "stario.http.client.transport",
        "Send": "stario.http.client.transport",
        "Transport": "stario.http.client.transport",
        "tls_context": "stario.http.client.transport",
    },
    (
        "app",
        "client",
        "cookies",
        "dial",
        "encode",
        "errors",
        "h1",
        "h2",
        "models",
        "pool",
        "proxy",
        "transport",
        "types",
    ),
)


__all__ = [
    "AppTransport",
    "Client",
    "ClientError",
    "ClientMiddleware",
    "ConnectError",
    "CookieJar",
    "ForeignLoopError",
    "ProtocolError",
    "Request",
    "Response",
    "ResponseTooLarge",
    "Send",
    "StatusError",
    "Transport",
    "bearer",
    "tls_context",
]
