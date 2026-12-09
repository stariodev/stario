"""The client's errors. A passed deadline raises the builtin `TimeoutError`.

`StatusError` lives beside `Response` in `models`, since it carries one.
"""

from stario.exceptions import StarioError


class ClientError(StarioError, RuntimeError):
    """Base of the client's errors (a `RuntimeError`, as `TestClient` raised before)."""

    __module__ = "stario.http.client"  # the public path: repr, tracebacks, pickle


class ConnectError(ClientError):
    """No connection: DNS, TCP, TLS or the proxy failed before a request was sent."""

    __module__ = "stario.http.client"  # the public path: repr, tracebacks, pickle


class ProtocolError(ClientError):
    """The peer broke HTTP. The connection is closed; nothing was returned."""

    __module__ = "stario.http.client"  # the public path: repr, tracebacks, pickle


class ResponseTooLarge(ClientError):
    """A whole response body passed `max_response_bytes` (counted decoded)."""

    __module__ = "stario.http.client"  # the public path: repr, tracebacks, pickle


class _ForeignLoopError(ClientError):
    """A response was read or closed on another event loop than the one that
    sent its request. Nothing changed: the owning loop can still use it.

    Private: it signals a programming bug, not a condition to handle, so the
    public errors stay five. Catch `ClientError` if you must.
    """

    __module__ = "stario.http.client"  # shown beside the public errors


def foreign_loop_error() -> _ForeignLoopError:
    return _ForeignLoopError(
        "This response belongs to another event loop: its body is read, "
        "and the response closed, on the loop that sent the request.",
        help_text="Read the body there and hand the bytes on (Relay wakes "
        "another thread's handler).",
    )
