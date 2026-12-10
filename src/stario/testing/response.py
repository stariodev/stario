"""`TestResponse` and `TestStreamResponse`: the client's `Response` plus what a test can see."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING, Literal, Self
from uuid import UUID

from stario._deprecate import warn_deprecated
from stario.http.client._cookies import parse_set_cookie_headers
from stario.http.client._errors import ClientError
from stario.http.client._models import MAX_EVENT_BYTES, Response, StatusError
from stario.http.headers import Headers
from stario.testing._events59 import CompatEvents
from stario.testing.models import ClientRequest

if TYPE_CHECKING:
    from stario.http.client._memory import AppBody


def _copy[R: Response](
    cls: type[R], response: Response, body: AppBody | None, request: ClientRequest
) -> R:
    new = cls.__new__(cls)
    for name in Response.__slots__:
        setattr(new, name, getattr(response, name))
    new.request = request  # type: ignore[assignment]
    new.span_id = body.span_id if body is not None else None  # type: ignore[attr-defined]
    return new


@dataclass(eq=True, repr=True)
class TestResponse(Response):
    """Buffered HTTP result from `TestClient.get`, `TestClient.post`, etc.

    The body is fully buffered; `Content-Encoding` is decoded when present.
    Pair `span_id` with `TestClient.tracer` for assertions.

    A dataclass with the 5.9 fields, as in 5.9: `==`, `repr`,
    `dataclasses.fields`, `replace` and `asdict` work as they did. It is
    also the client's `Response`, so `text`, `json()`, `raise_for_status()`,
    `http_version` and `elapsed` work too.
    """

    __test__ = False
    __slots__ = ("_cookies", "span_id")

    # The 5.9 fields, in the 5.9 order. `content` and `cookies` are
    # properties of `Response`; their setters are added below the class.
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
            cookies=parse_set_cookie_headers(response.headers.getlist("set-cookie")),
        )
        new.http_version = response.http_version
        new.elapsed = response.elapsed
        return new

    def raise_for_status(self) -> Self:
        """Raise `StatusError` (a `RuntimeError`) on a 4xx or 5xx.

        The message is the 5.9 one, `"<status> <reason>: <body>"`, with the
        whole body: a test failure shows all of it.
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

    Use `body`, `iter_bytes`, `iter_lines` or `iter_events` to read the body
    as the handler writes it. Leaving the `stream` context hangs up the
    connection (the handler sees `c.disconnected`) and waits for the handler
    to finish, up to the request's deadline; a handler still running then
    is cancelled.
    """

    __test__ = False
    __slots__ = ("_compat", "span_id")

    span_id: UUID
    request: ClientRequest  # pyrefly: ignore[bad-override]
    _compat: CompatEvents | None

    @classmethod
    def _of(
        cls, response: Response, body: AppBody | None, request: ClientRequest
    ) -> Self:
        new = _copy(cls, response, body, request)
        new._compat = None
        return new

    @property
    def cookies(self) -> dict[str, str]:
        """Cookies this response set, read with `http.cookies` as in 5.9."""
        return parse_set_cookie_headers(self.headers.getlist("set-cookie"))

    async def iter_events(  # pyrefly: ignore[bad-override]
        self,
        *,
        rules: Literal["whatwg"] | None = None,
        max_event_bytes: int = MAX_EVENT_BYTES,
    ) -> AsyncIterator[dict[str, str]]:
        """Parse `text/event-stream` into dicts (keys `event`, `data`, `id`).

        `rules="whatwg"` reads by the WHATWG rules, as `Response.iter_events`
        does and as 6.0 will by default: events with no data are not
        yielded, `id` carries over, one space is stripped after the colon,
        and an event over `max_event_bytes` raises `ProtocolError`.

        Without it (deprecated), the stream is read by the 5.9 rules: a
        comment or an event with no data is yielded as `{}` or
        `{"event": ...}`, `id` is on its own event only, all spaces after
        the colon are stripped, and keys come in the order of their lines.
        A `DeprecationWarning` (once per stream) says so when the 6.0 output
        differs for this stream, and when an event is over
        `max_event_bytes`, which does not raise here. An unfinished event
        over 64 MiB still ends the response with `ProtocolError`.
        """
        if rules == "whatwg":
            if self._compat is not None:
                raise ClientError(
                    "This stream is already read by the 5.9 rules.",
                    help_text='Pass rules="whatwg" to every iter_events() call of a response.',
                )
            async for event in super().iter_events(max_event_bytes=max_event_bytes):
                yield event
            return
        if rules is not None:
            raise ValueError(f'rules must be "whatwg" or None, not {rules!r}')
        if max_event_bytes <= 0:
            raise ValueError("max_event_bytes must be positive")
        compat = self._compat
        if compat is None:
            if self._events is not None:
                raise ClientError(
                    'This stream is already read with rules="whatwg".',
                    help_text='Pass rules="whatwg" to every iter_events() call of a response.',
                )
            self._compat = compat = CompatEvents(max_event_bytes)
            if self._content is not None:
                compat.feed(self._content)
                compat.complete = True
        while True:
            self._check_loop()  # before the buffered events are touched
            try:
                event = compat.next()
            except ClientError:
                await self._abort()
                raise
            if compat.warnings:
                for message in compat.warnings:
                    warn_deprecated(message)
                compat.warnings.clear()
            if event is not None:
                yield event
                continue
            chunk = None if compat.complete else await self._next_piece()
            if chunk is None:
                compat.end()
                for message in compat.warnings:
                    warn_deprecated(message)
                compat.warnings.clear()
                return
            compat.feed(chunk)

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
