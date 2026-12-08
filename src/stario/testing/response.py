"""`TestResponse` and `TestStreamResponse`: the client's `Response` plus what a test can see."""

from __future__ import annotations

from typing import TYPE_CHECKING, Self
from uuid import UUID

from stario.http.client.models import Response
from stario.testing.models import ClientRequest

if TYPE_CHECKING:
    from stario.http.client.app import AppBody


def _copy[R: Response](
    cls: type[R], response: Response, body: AppBody | None, request: ClientRequest
) -> R:
    new = cls.__new__(cls)
    for name in Response.__slots__:
        setattr(new, name, getattr(response, name))
    new.request = request  # type: ignore[assignment]
    new.span_id = body.span_id if body is not None else None  # type: ignore[attr-defined]
    return new


class TestResponse(Response):
    """Buffered HTTP result from `TestClient.get`, `TestClient.post`, etc.

    The body is fully buffered; `Content-Encoding` is decoded when present.
    Pair `span_id` with `TestClient.tracer` for assertions.
    """

    __test__ = False
    __slots__ = ("span_id",)

    span_id: UUID
    request: ClientRequest  # pyrefly: ignore[bad-override]
    history: list[TestResponse]  # pyrefly: ignore[bad-override]

    @classmethod
    def _of(
        cls, response: Response, body: AppBody | None, request: ClientRequest
    ) -> Self:
        return _copy(cls, response, body, request)


class TestStreamResponse(Response):
    """Streaming result from `TestClient.stream` once response headers exist.

    Use `body`, `iter_bytes`, `iter_lines` or `iter_events` to read the body
    as the handler writes it. Leaving the `stream` context hangs up the
    connection (the handler sees `c.disconnected`) and waits for the handler
    to finish.
    """

    __test__ = False
    __slots__ = ("span_id",)

    span_id: UUID
    request: ClientRequest  # pyrefly: ignore[bad-override]

    @classmethod
    def _of(
        cls, response: Response, body: AppBody | None, request: ClientRequest
    ) -> Self:
        return _copy(cls, response, body, request)

    def _app_body(self) -> AppBody:
        body = self._body
        assert body is not None
        return body  # type: ignore[return-value]

    @property
    def disconnected(self) -> bool:
        """True once the test (or the server) closed this connection."""
        return self._app_body().disconnected

    def disconnect(self) -> None:
        """Hang up now instead of at the end of the `stream` block."""
        self._app_body().hang_up()
