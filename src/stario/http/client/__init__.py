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

from stario.http.client.app import AppTransport
from stario.http.client.client import Client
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
    "tls_context",
]
