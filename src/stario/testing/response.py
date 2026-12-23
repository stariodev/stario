"""`TestResponse` and `TestStreamResponse`: the client's `Response` plus what a test can see."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING, Self
from uuid import UUID

from stario.http.client._cookies import set_cookie_values
from stario.http.client._models import Response, StatusError
from stario.http.headers import Headers
from stario.testing.models import ClientRequest

if TYPE_CHECKING:
    from stario.http.client._memory import AppBody


@dataclass(eq=True, repr=True)
class TestResponse(Response):
    """Buffered HTTP result from `TestClient.get`, `TestClient.post`, etc.

    The body is fully buffered; `Content-Encoding` is decoded when present.
    Pair `span_id` with `TestClient.tracer` for assertions.

    A dataclass with `==`, `repr`, `dataclasses.fields`, `replace`, and `asdict`,
    plus the client's `Response` surface (`text`, `json()`, `raise_for_status()`,
    `http_version`, and `elapsed`).
    """

    __test__ = False
    __slots__ = ("_cookies", "span_id")

    status_code: int
    url: str
    headers: Headers
    content: bytes = field()  # pyrefly: ignore[bad-override]
    request: ClientRequest  # pyrefly: ignore[bad-override]
    span_id: UUID
    history: list[TestResponse] = field(default_factory=lambda: [])  # pyrefly: ignore[bad-override]
    cookies: dict[str, str] = field(default_factory=lambda: {})  # pyrefly: ignore[bad-override]

    def __post_init__(self) -> None:
        self.http_version = "HTTP/1.1"
        self.elapsed = timedelta(0)
        self._start_body(None, self._content, None, None)

    @classmethod
    def _of(
        cls, response: Response, body: AppBody | None, request: ClientRequest
    ) -> Self:
        new = cls(
            status_code=response.status_code,
            url=response.url,
            headers=response.headers,
            content=response.content,
            request=request,
            span_id=body.span_id if body is not None else None,  # type: ignore[arg-type]
            cookies=set_cookie_values(response.headers.getlist("set-cookie")),
        )
        new.http_version = response.http_version
        new.elapsed = response.elapsed
        new.decoded_from = response.decoded_from
        return new

    def raise_for_status(self) -> Self:
        """Raise `StatusError` (a `RuntimeError`) on a 4xx or 5xx.

        The message includes the full response text so a test failure shows it.
        """
        if self.status_code >= 400:
            raise StatusError(
                f"{self.status_code} {self.reason_phrase}: {self.text}",
                response=self,
            )
        return self


def _get_content(self: TestResponse) -> bytes:
    return self._content  # type: ignore[return-value]


def _set_content(self: TestResponse, value: bytes) -> None:
    self._content = value


def _get_cookies(self: TestResponse) -> dict[str, str]:
    return self._cookies  # pyrefly: ignore[missing-attribute]


def _set_cookies(self: TestResponse, value: dict[str, str]) -> None:
    self._cookies = value  # pyrefly: ignore[missing-attribute]


# Set after the dataclass is made: in the class body they would read as the
# fields' defaults.
TestResponse.content = property(_get_content, _set_content)  # type: ignore[assignment]
TestResponse.cookies = property(_get_cookies, _set_cookies)  # type: ignore[assignment]


class TestStreamResponse(Response):
    """Streaming result from `TestClient.stream` once response headers exist.

    Use `body`, `iter_bytes`, `iter_lines` or `iter_events` (WHATWG SSE rules)
    to read the body as the handler writes it. Leaving the `stream` context
    hangs up the connection (the handler sees `c.disconnected`) and waits up
    to `DEFAULT_GRACEFUL_SHUTDOWN_TIMEOUT` (5 s, cut to the request's deadline
    if shorter) for the handler to finish; a handler still running then is
    cancelled.
    """

    __test__ = False
    __slots__ = ("span_id",)

    span_id: UUID
    request: ClientRequest  # pyrefly: ignore[bad-override]

    @classmethod
    def _of(
        cls, response: Response, body: AppBody | None, request: ClientRequest
    ) -> Self:
        new = cls.__new__(cls)
        for name in Response.__slots__:
            setattr(new, name, getattr(response, name))
        new.request = request  # type: ignore[assignment]
        new.span_id = body.span_id if body is not None else None  # type: ignore[assignment]
        return new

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
