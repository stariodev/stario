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
    from stario.http.client._client import Client, bearer, merge_headers
    from stario.http.client._cookies import CookieJar
    from stario.http.client._errors import (
        ClientError,
        ConnectError,
        ForeignLoopError,
        ProtocolError,
        ResponseTooLarge,
    )
    from stario.http.client._memory import AppTransport
    from stario.http.client._models import Request, Response, StatusError
    from stario.http.client._transport import (
        ClientMiddleware,
        Send,
        Transport,
        tls_context,
    )


# Names load on first use, and this package imports none of its submodules
# when it loads (see stario._lazy). The in-memory transport runs a Stario
# app, so it loads the server: a process that only calls out never reads it.
install(
    globals(),
    {
        "AppTransport": "stario.http.client._memory",
        "Client": "stario.http.client._client",
        "bearer": "stario.http.client._client",
        "merge_headers": "stario.http.client._client",
        "CookieJar": "stario.http.client._cookies",
        "ClientError": "stario.http.client._errors",
        "ConnectError": "stario.http.client._errors",
        "ForeignLoopError": "stario.http.client._errors",
        "ProtocolError": "stario.http.client._errors",
        "ResponseTooLarge": "stario.http.client._errors",
        "Request": "stario.http.client._models",
        "Response": "stario.http.client._models",
        "StatusError": "stario.http.client._models",
        "ClientMiddleware": "stario.http.client._transport",
        "Send": "stario.http.client._transport",
        "Transport": "stario.http.client._transport",
        "tls_context": "stario.http.client._transport",
    },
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
    "merge_headers",
    "tls_context",
]
