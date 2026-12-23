"""Handler-task finish: record failures on the span, send 500, close the span.

The framework's own exception (`RequestBodyError`) maps to
HTTP when nothing was sent; everything else is recorded and becomes a 500.
A write-then-raise keeps the bytes already on the wire. Cancellation still aborts.
A handler that returns with no bytes is a span error while the client is still
connected. A client that already left is not: abort, mark the span with
`request.client_left`, and do not fail or log. The same holds for a handler
that ends with `ClientDisconnected` because its client left. When the server
closed the connection itself (`w.server_closed`), the span gets
`request.server_closed` instead: a clean return is quiet, and a
`ClientDisconnected` gets an info log line when there is no span.
Without a recording span the failure falls back to the `stario.http` logger —
otherwise the crash would leave no trace at all.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from stario.exceptions import (
    ClientDisconnected,
    RequestBodyError,
    StarioError,
)
from stario.http.context import Context
from stario.http.writer import Writer
from stario.telemetry.core import Span
from stario.telemetry.noop import NoOpSpan

_log = logging.getLogger("stario.http")

_INTERNAL_ERROR = b"Internal Server Error"
_PLAIN = b"text/plain; charset=utf-8"
_ERROR_ENTITY_HEADERS = (
    "date",
    "transfer-encoding",
    "content-type",
    "content-length",
    "content-encoding",
)


def _clear_error_headers(w: Writer) -> None:
    """Drop entity headers a handler staged before failing; respond() supplies its own."""
    headers = w.headers
    for name in _ERROR_ENTITY_HEADERS:
        headers.remove(name)


def _server_closed(w: Writer) -> bool:
    """True when the server, not the client, ended the connection."""
    return bool(getattr(w, "server_closed", False))


def _client_left(c: Context, w: Writer) -> bool:
    """True when this request's client is gone.

    App shutdown alone is not enough: a connected client still needs a response.
    A connection the server closed itself (a protocol error in the request)
    is not a client that left.
    """
    if _server_closed(w):
        return False
    if c.disconnected:
        return True
    return w.closing and not c.shutting_down


def _finish_incomplete(w: Writer) -> None:
    """500 if the handler never started a response; otherwise abort."""
    if w.completed:
        return
    if w.started:
        w.abort()
        return
    try:
        _clear_error_headers(w)
        w.headers.set("connection", "close")
        w.respond(_INTERNAL_ERROR, _PLAIN, 500)
    except Exception:
        w.abort()


def _answer_framework_exception(w: Writer, exc: BaseException) -> BaseException | None:
    """Map Stario's own exceptions to a response.

    Returns ``None`` when answered, else the exception to log on the 500
    path: ``exc`` itself, or the ``StarioError`` that answering raised.
    """
    try:
        if isinstance(exc, RequestBodyError):
            _clear_error_headers(w)
            if exc.status_code == 408:
                # The upload stalled; the connection is not worth keeping
                # (RFC 9110 15.5.9: a 408 carries the close option).
                w.headers.set("connection", "close")
            w.text(exc.detail, exc.status_code)
            return None
    except StarioError as error:
        return error
    return exc


def finish_request_span(
    span: Span | None,
    *,
    status: int | None = None,
    method: str | None = None,
    path: str | None = None,
) -> None:
    """Start and end a request span. Skips `None` / `NoOpSpan`. Does not `fail`."""
    if span is None or type(span) is NoOpSpan:
        return
    span.start()
    if method is not None or path is not None:
        attrs: dict[str, str] = {}
        if method is not None:
            attrs["request.method"] = method
        if path is not None:
            attrs["request.path"] = path
        span.attrs(attrs)
    if status is not None:
        span.attr("response.status_code", status)
    span.end()


def on_handler_done(c: Context, w: Writer, task: asyncio.Task[Any]) -> None:
    """Run after the handler task finishes (success, failure, or cancel)."""
    if not task.done():
        return
    span = c.span
    record = span is not None and type(span) is not NoOpSpan

    if not task.cancelled():
        exc = task.exception()
        if exc is None and w.completed:
            if record:
                status = w.status_code
                if status is not None:
                    span.attr("response.status_code", status)
                span.end()
            return
    else:
        exc = None

    if task.cancelled():
        if not w.completed:
            if record and _client_left(c, w):
                # alive() cancels the handler on disconnect; not a failure.
                span.attr("request.client_left", True)
            w.abort()
    else:
        if exc is None:
            if w.started and not w.completed:
                # Streamed body, clean return: finish the frame the handler left open.
                try:
                    w.end()
                except Exception as end_exc:
                    if record:
                        span.fail(str(end_exc) or type(end_exc).__name__)
                        span.exception(end_exc)
                    else:
                        _log.exception("Failed to finish streamed response")
                    w.abort()
            elif not w.completed:
                if _server_closed(w):
                    # The server closed the connection (bad framing, a limit)
                    # and its protocol error was the answer: a quiet end,
                    # as for a client that left. Not a handler bug to log.
                    if record:
                        span.attr("request.server_closed", True)
                    w.abort()
                elif _client_left(c, w):
                    # A 500 here is text/plain. Datastar retries that, so a
                    # client that already left becomes a request storm.
                    if record:
                        span.attr("request.client_left", True)
                    w.abort()
                else:
                    if record:
                        span.fail(
                            "Handler returned without sending a response "
                            f"({c.req.method} {c.req.path})"
                        )
                    else:
                        _log.error(
                            "Handler returned without sending a response (%s %s)",
                            c.req.method,
                            c.req.path,
                        )
                    _finish_incomplete(w)
        elif isinstance(exc, ClientDisconnected) and _server_closed(w):
            # The server closed the connection (a malformed body, trailers
            # past the limit): say so, not "the client left".
            if record:
                span.attr("request.server_closed", True)
            else:
                _log.info(
                    "Connection closed by the server during the handler (%s %s)",
                    c.req.method,
                    c.req.path,
                )
            if not w.completed:
                w.abort()
        elif isinstance(exc, ClientDisconnected) and _client_left(c, w):
            # A body read found the client gone: a quiet end, as a cancel
            # by alive() is.
            if record:
                span.attr("request.client_left", True)
            if not w.completed:
                w.abort()
        else:
            if not w.started:
                exc = _answer_framework_exception(w, exc)
            if exc is not None:
                if record:
                    # The span carries status, message, and traceback.
                    span.fail(str(exc) or type(exc).__name__)
                    span.exception(exc)
                else:
                    _log.error("Handler failed", exc_info=exc)
                _finish_incomplete(w)

    if record:
        finish_request_span(span, status=w.status_code)
