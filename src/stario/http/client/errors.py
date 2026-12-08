"""The client's errors. A passed deadline raises the builtin `TimeoutError`.

`StatusError` lives beside `Response` in `models`, since it carries one.
"""

from stario.exceptions import StarioError


class ClientError(StarioError, RuntimeError):
    """Base of the client's errors (a `RuntimeError`, as `TestClient` raised before)."""


class ConnectError(ClientError):
    """No connection: DNS, TCP, TLS or the proxy failed before a request was sent."""


class ProtocolError(ClientError):
    """The peer broke HTTP. The connection is closed; nothing was returned."""


class ResponseTooLarge(ClientError):
    """A whole response body passed `max_response_bytes` (counted decoded)."""
