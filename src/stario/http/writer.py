"""Writer protocol: status, headers, and body for one response.

The Cython ``RequestHandle`` implements this (one per handler call; it raises
once the handler has returned). `TestClient` runs the production protocol,
so it uses the same writer. There is no Python production writer.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, Self

if TYPE_CHECKING:
    from stario.http.headers import Headers
    from stario.json import JsonValue
    from stario.markup.types import HtmlElement


class Writer(Protocol):
    """Low-level HTTP response for one request.

    Set headers on ``headers``, then ``respond`` for a whole body or
    ``write_headers`` followed by ``write`` / ``end`` for streaming.

    To a client that left, ``write``, ``drain``, ``respond``, ``end`` and
    ``write_headers`` do nothing and never raise, on HTTP/1.1 and HTTP/2, in
    any task. ``disconnected`` is the signal, as ``r.Context()`` is in Go's
    net/http.

    The rule holds until the request finishes. Once the handler has
    returned and the response is complete, ``write``, ``write_headers`` and
    ``respond`` raise ``StarioRuntime``, and ``end``, ``drain`` and
    ``abort`` do nothing. Background work must not write to such a request.
    """

    headers: Headers

    @property
    def status_code(self) -> int | None:
        """HTTP status after headers were sent, else ``None``."""
        ...

    @property
    def started(self) -> bool:
        """``True`` once the status line and headers have been sent."""
        ...

    @property
    def completed(self) -> bool:
        """``True`` after ``end`` / ``respond`` / ``abort`` finished the response."""
        ...

    @property
    def closing(self) -> bool:
        """Whether this response should stop.

        True when the connection is closing or closed, when this request's
        client left (an HTTP/2 reset included), or when the app drains. Use
        ``disconnected`` to see only whether the client left.
        """
        ...

    @property
    def disconnected(self) -> bool:
        """``True`` once this request's client left; the same as ``c.disconnected``.

        HTTP/1.1: the connection closed. HTTP/2: the stream was reset or the
        connection was lost. A broadcaster that holds only ``w`` drops a gone
        subscriber with ``if w.disconnected: subs.remove(w)``. A connection
        the server closed reads ``True`` too, once it has closed (on a later
        turn of the event loop, not yet when the body read raises); writes go
        nowhere either way. ``w.server_closed`` is ``True`` at once and tells
        the two apart.
        """
        ...

    @property
    def server_closed(self) -> bool:
        """``True`` when the server closed the connection on a protocol error."""
        ...

    def respond(self, body: bytes, content_type: bytes, status: int = 200) -> None:
        """Send a full response in one shot."""
        ...

    def abort(self) -> None:
        """Close without framing a failed started response as complete."""
        ...

    def write_headers(self, status_code: int) -> Self:
        """Send the status line and current ``headers`` (at most once).

        HEAD is handled by the server: the headers go out exactly as declared
        (``Content-Length`` keeps the GET entity size) and the body is dropped.
        """
        ...

    def write(self, data: bytes) -> Self:
        """Write one body chunk; sends default ``200`` headers if needed.

        To a client that left, it does nothing and never raises; check
        ``disconnected`` to stop.
        """
        ...

    async def drain(self) -> None:
        """Wait until the client has taken enough of what was written.

        ``write()`` never blocks, so a loop writing large chunks to a slow
        client would buffer everything in memory. ``await w.drain()`` after
        each chunk keeps that bounded. Returns at once while the connection
        keeps up (yielding to the loop once per 256 such calls), or once it is
        closed (check ``closing``). To a
        client that left it yields to the event loop once and returns; it
        never raises, so a loop that never checks cannot hold the loop.
        """
        ...

    def end(self, data: bytes | None = None) -> None:
        """Finish the response. Optional final body bytes."""
        ...

    def text(self, body: str, status: int = 200) -> None:
        """Send `body` as UTF-8 ``text/plain`` and finish the response."""
        ...

    def json(self, value: JsonValue, status: int = 200) -> None:
        """Serialize `value` to compact UTF-8 JSON and finish the response."""
        ...

    def html(
        self,
        content: bytes | HtmlElement,
        status: int = 200,
    ) -> None:
        """Send markup nodes, a ``SafeString``, or ``bytes`` as ``text/html``.

        A plain ``str`` raises: it is text everywhere else, so finished HTML
        says so with ``SafeString(page)``.
        """
        ...

    def redirect(self, url: str, status: int = 303) -> None:
        """Send a redirect with an empty body and a ``Location`` header (default ``303 See Other``)."""
        ...

    def empty(self, status: int = 204) -> None:
        """Finish with no message body (default ``204 No Content``)."""
        ...


__all__ = ["Writer"]
