"""The transport contract, and the network transport's settings.

A transport is a `Send`: request in, response out (at the headers). Go's
rule holds: it never interprets a response (no redirects, no cookies, no
status checks), and it raises only when there is no response. Client
middleware turns a `Send` into a `Send`, as server middleware wraps a
handler.
"""

from __future__ import annotations

import ssl
from collections.abc import Awaitable, Callable

from stario.http.client.errors import ConnectError
from stario.http.client.models import Request, Response

type Send = Callable[[Request], Awaitable[Response]]
type ClientMiddleware = Callable[[Send], Send]


class Transport:
    """Connections to the network: TCP, TLS, HTTP/1.1 and HTTP/2.

    Not built yet: the settings are accepted so code can be written against
    them, and every request raises `ConnectError`. Use `AppTransport` for an
    app in memory.
    """

    def __init__(
        self,
        *,
        tls: ssl.SSLContext | None = None,
        http2: bool = True,
        cleartext_http2: bool = False,
    ) -> None:
        self.tls = tls
        self.http2 = http2
        self.cleartext_http2 = cleartext_http2

    async def __call__(self, request: Request) -> Response:
        raise ConnectError(
            "Stario's network transport is not built yet",
            context={"url": request.url},
            help_text="Pass transport=AppTransport(app) to call a Stario app in memory.",
        )

    async def aclose(self) -> None:
        return None
