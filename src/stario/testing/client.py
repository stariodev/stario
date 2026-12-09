"""In-process async HTTP test client: a `Client` whose transport is the app."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterable, Callable, Iterable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import format_datetime
from types import TracebackType
from typing import Any, Self
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit, urlunsplit
from uuid import UUID

from stario._cookie_wire import morsels_from_lines
from stario._deprecate import warn_deprecated
from stario.http.app import App
from stario.http.bootstrap import AppRun, Bootstrap
from stario.http.client._client import Client, _merge_headers
from stario.http.client._encode import (
    CookieMap,
    FileData,
    FormData,
    HeaderMap,
    QueryParamInput,
    expand_pairs,
)
from stario.http.client._errors import ClientError
from stario.http.client._h1 import start_request
from stario.http.client._memory import AppBody, AppTransport
from stario.http.client._models import Request, Response
from stario.http.client._url import absolute_url
from stario.http.compression import CompressionConfig
from stario.http.config import DEFAULT_GRACEFUL_SHUTDOWN_TIMEOUT, RequestPolicy
from stario.http.drain import record_cancelled, task_name
from stario.http.headers import Headers
from stario.telemetry.core import Span
from stario.testing.load import aload_run
from stario.testing.models import ClientRequest
from stario.testing.response import TestResponse, TestStreamResponse
from stario.testing.tracer import TestTracer
from stario_cython.client import ClientProtocol
from stario_cython.protocol import Connections


@dataclass(slots=True, frozen=True)
class TestExchange:
    __test__ = False

    request: ClientRequest
    response: TestResponse


class _TestTransport(AppTransport):
    """`AppTransport` that records each request's span id from the test tracer,
    and sends a test's own `host` header as the `Host` line."""

    def __init__(
        self,
        app: App,
        *,
        tracer: TestTracer,
        compression: CompressionConfig,
        requests: RequestPolicy,
        connections: Connections,
        http2: bool = False,
    ) -> None:
        super().__init__(
            app,
            compression=compression,
            requests=requests,
            tracer=tracer,
            http2=http2,
        )
        self.connections = connections
        self._test_tracer = tracer

    def _host(self, request: Request) -> str | None:
        return request.headers.get("host")

    _keep_encoding = True  # 5.9 showed the server's headers
    # Leaving a `stream()` block waits for the handler until the deadline.
    _close_grace = None

    async def __call__(self, request: Request) -> Response:
        response = await super().__call__(request)
        body = response._body
        if isinstance(body, AppBody) and body.span_id is None:
            # A streamed body with a declared length: the server opens the
            # request's span only when the first body bytes arrive.
            body.span_id = self._test_tracer.last_created
            if body.span_id is None:
                await response._abort()
                raise RuntimeError("The protocol did not open a request span.")
        return response

    def _before_send(self) -> None:
        self._test_tracer.last_created = None

    def _after_send(self, body: AppBody) -> None:
        # None for a streamed body with a declared length: `__call__` takes
        # the span once the response head arrives.
        body.span_id = self._test_tracer.last_created

    def _start_h1(
        self, client: ClientProtocol, request: Request
    ) -> AsyncIterable[bytes] | None:
        """A test's own `transfer-encoding` goes on the wire, as in 5.9.

        `stario.Client` refuses that header. 5.9's `TestClient` sent it next
        to the `content-length` it wrote, so the app answered 400; this keeps
        that outcome (and warns, in `TestClient._prepare`). The head is
        written by the client without the header, then the header is put in.
        """
        values = request.headers.getlist("transfer-encoding")
        if not values:
            return super()._start_h1(client, request)
        own = request.headers
        clean = Headers()
        for name, value in own.unsafe_items():
            if name != b"transfer-encoding":
                clean.unsafe_add(name, value)
        wire = client.transport
        capture = _Capture()
        request.headers = clean
        client.connection_made(capture)
        try:
            stream = start_request(client, request, host=self._host(request))
        finally:
            client.connection_made(wire)
            request.headers = own
        head, _, rest = bytes(capture.data).partition(b"\r\n\r\n")
        for value in values:
            head += b"\r\ntransfer-encoding: " + value.encode("latin-1")
        wire.write(head + b"\r\n\r\n" + rest)
        return stream


class _Capture(asyncio.Transport):
    """Collects what the client writes (the head with a test's own framing)."""

    def __init__(self) -> None:
        super().__init__()
        self.data = bytearray()

    def write(self, data: Any) -> None:
        self.data += data

    def is_closing(self) -> bool:
        return False


class _TestCookies:
    """The 5.x flat jar: every cookie on every request, `Set-Cookie` stored by name.

    It reads `TestClient.cookies` on every hop, so a test that replaces that
    dict (`client.cookies = {...}`) changes what the next request sends, as
    in 5.9.
    """

    __slots__ = ("_owner",)

    def __init__(self, owner: TestClient) -> None:
        self._owner = owner

    def cookies_for(self, host: str, path: str, secure: bool) -> list[tuple[str, str]]:
        return list(self._owner.cookies.items())

    def store(self, host: str, path: str, secure: bool, lines: Iterable[str]) -> None:
        jar = self._owner.cookies
        for name, morsel in morsels_from_lines(lines):
            if morsel["max-age"] == "0" or morsel.value == "":
                jar.pop(name, None)
            else:
                jar[name] = morsel.value


def _test_url(base_url: str, url: str, params: Sequence[QueryParamInput | None]) -> str:
    """The URL as 5.x wrote it: joined to `base_url`, the query re-encoded.

    A path is joined to `base_url` (a leading "/" is dropped). The query is
    parsed and written again with `urlencode`, so `?q=a b` goes as `q=a+b`
    and `?flag` as `flag=`, as `TestClient` sent them in 5.9.
    """
    parts = urlsplit(urljoin(base_url.rstrip("/") + "/", url.lstrip("/")))
    path = quote(parts.path or "/", safe="/%!$&'()*+,;=:@~")
    items = parse_qsl(parts.query, keep_blank_values=True)
    for extra in params:
        if extra is not None:
            items.extend(expand_pairs(extra))
    query = urlencode(items, doseq=True)
    return absolute_url(urlunsplit((parts.scheme, parts.netloc, path, query, "")))


# The redirect hops a `TestClient.request` call has read so far, so that a
# chain that fails still records each of them in `exchanges`, as 5.9 did.
_HOPS: ContextVar[list[Response] | None] = ContextVar("_HOPS", default=None)


class _TestClientCore(Client):
    """`Client` with `TestClient`'s 5.x redirect rules.

    Every host is the same app here, so nothing is dropped when a redirect
    changes host, and 301 / 302 / 303 turn any method but HEAD into GET.
    """

    _keep_caller_cookie = False
    _slurp_hops = False  # 5.9 read every hop whole

    def _url(self, url: str, params: Sequence[QueryParamInput | None]) -> str:
        return _test_url(self.base_url, url, params)

    def _leaves_origin(self, url: str, target: str) -> bool:
        return False

    def _hop_read(self, response: Response) -> None:
        hops = _HOPS.get()
        if hops is not None:
            hops.append(response)

    def _update_call_cookies(self, cookies: dict[str, str], response: Response) -> None:
        # The 5.9 reading of `Set-Cookie`, as `_TestCookies.store` keeps it.
        for name, morsel in morsels_from_lines(response.headers.getlist("set-cookie")):
            if morsel["max-age"] == "0" or morsel.value == "":
                cookies.pop(name, None)
            else:
                cookies[name] = morsel.value

    def _next_request(
        self, request: Request, response: Response, call_headers: Headers
    ) -> Request | None:
        try:
            target = _test_url(
                self.base_url,
                urljoin(response.url, response.headers.get("location") or ""),
                (),
            )
        except ValueError:
            return None
        method, content = request.method, request.content
        headers = Headers()
        for name, value in request.headers.unsafe_items():
            headers.unsafe_add(name, value)
        headers.remove("cookie")  # set again from the jar for the next hop
        if response.status_code in (301, 302, 303) and method != "HEAD":
            method, content = "GET", None
            headers.remove("content-type")
        return Request(
            method,
            target,
            headers=headers,
            content=content,
            timeout=request.timeout,
            stall_timeout=request.stall_timeout,
            deadline=request.deadline,
            span=request.span,
        )

    async def _follow(self, *args: Any, **kwargs: Any) -> Response:
        try:
            return await super()._follow(*args, **kwargs)
        except TimeoutError as exc:
            message = str(exc)
            if message.startswith("No complete response"):
                raise TimeoutError(f"TestClient: no{message[2:]}") from None
            raise
        except ClientError as exc:
            if exc.message.startswith("Too many redirects"):
                # The 5.9 message, without the client's context and help.
                raise ClientError(exc.message) from None
            raise


def _client_request(request: Request) -> ClientRequest:
    """The request as 5.x recorded it: headers include host, length and cookie."""
    parts = urlsplit(request.url)
    headers = Headers()
    cookie = None
    for name, value in request.headers.unsafe_items():
        if name == b"cookie":
            cookie = value
        else:
            headers.unsafe_add(name, value)
    body = request.content if isinstance(request.content, bytes) else b""
    if body:
        headers.set("content-length", str(len(body)))
    headers.setdefault("host", parts.netloc)
    if cookie is not None:
        headers.unsafe_set(b"cookie", cookie)
    return ClientRequest(
        method=request.method,
        url=request.url,
        path=parts.path,
        query_string=parts.query,
        headers=headers,
        content=body,
    )


def _app_body(response: Response) -> AppBody | None:
    body = response._body
    return body if isinstance(body, AppBody) else None


class TestClient:
    """Async HTTP client that drives an `App` through the real server protocol.

    Pass a wired `App` or the bootstrap async generator your program uses in
    production. Enter `async with TestClient(...)` first; `app` is then the
    live application. It is a `stario.Client` on `AppTransport`: every
    request is written as HTTP/1.1 (HTTP/2 with `http2=True`) by the client and fed to the same
    `HttpProtocol` that `serve()` runs, on an in-memory connection, and the
    response is read by the client's parser. Routing, 308 / 400 target
    answers, framing, compression, and the request span all come from
    production code.

    Cookies are a flat jar (`client.cookies`, a dict): every cookie goes
    with every request, whatever its host, and a `Set-Cookie` with an empty
    value or `Max-Age=0` removes one. A `host` header is sent as given, so
    routes on `//{sub}.example.com/...` can be tested; the URL stays
    `base_url`. Redirects keep the 5.x rules: 301 / 302 / 303 turn any method
    but HEAD into GET, and headers and cookies follow every hop.

    Buffered requests — `get` / `post` / … return a `TestResponse` once the
    handler has finished: the whole body is in `content` and the request span
    is closed, so `client.tracer.get_span(response.span_id)` works right away.
    Redirects are followed up to `max_redirects` unless overridden per call.

    Streaming — `stream` yields a `TestStreamResponse` as soon as headers are
    in; read with `iter_bytes` / `iter_events`. Leaving the block hangs up
    (the handler sees `c.disconnected`) and waits for the handler to finish,
    up to the request's deadline (`timeout`, or `request_timeout`); a
    handler still running then is cancelled. An error that leaves the
    block cancels the handler at once.

    `timeout` / `request_timeout` cap one exchange. Past it the client hangs
    up, cancels that handler, and raises `TimeoutError`. `timeout=None` on a
    call means "the default" here (`request_timeout`); on `stario.Client` it
    means "no limit". `base_url` and `max_redirects` are read on every
    request. `TestResponse.iter_events()` reads WHATWG only;
    `TestStreamResponse.iter_events()` defaults to the 5.9 rules.

    Exit — open connections close, the `server.shutdown` span opens, the
    app's shutdown is signaled (so `app.shutting_down` work loops wake), and
    `drain_tasks` runs up to `shutdown_timeout`; tasks still pending past it
    are cancelled, like the server's graceful shutdown. Each cancel is a
    `server.shutdown.task_cancelled` event with the task name. Then bootstrap
    teardown (if any) matches normal app shutdown.
    """

    __test__ = False

    def __init__(
        self,
        app_or_bootstrap: App | Bootstrap,
        *,
        app_factory: Callable[[], App] | None = None,
        owns_shutdown: bool = True,
        base_url: str = "http://testserver",
        headers: HeaderMap | None = None,
        cookies: CookieMap | None = None,
        follow_redirects: bool = True,
        max_redirects: int = 20,
        compression: CompressionConfig | None = None,
        requests: RequestPolicy | None = None,
        request_timeout: float | None = 30.0,
        shutdown_timeout: float | None = DEFAULT_GRACEFUL_SHUTDOWN_TIMEOUT,
        http2: bool = False,
    ) -> None:
        """Wire the client.

        - `app_or_bootstrap`: Built `App` or production bootstrap async generator.
        - `app_factory`: Optional factory when using a bootstrap (default `App`).
        - `owns_shutdown`: When passing a built `App`, whether exiting the client
          signals `app.shutdown` (default `True`). Set `False` when an outer
          `aload_app` or `Server` owns the app's shutdown future.
        - `base_url`: Origin for relative URLs (default `http://testserver`).
        - `headers`: Default headers merged into every request.
        - `cookies`: Initial cookie jar (`dict`-like).
        - `follow_redirects`: Default for buffered requests; ignored by `stream`.
        - `max_redirects`: Buffered redirect cap.
        - `compression`: Server compression policy (default `CompressionConfig()`).
          Responses compress only when the request sends `Accept-Encoding`.
        - `requests`: Server request limits (default `RequestPolicy()`).
        - `request_timeout`: Default seconds per request; `None` means no timeout.
        - `shutdown_timeout`: Seconds exit waits for `app.create_task` work
          after signaling shutdown (default matches the server's
          `STARIO_GRACEFUL_SHUTDOWN_TIMEOUT`, 5 s). Past it, pending tasks are
          cancelled. `None` waits forever — a job that ignores
          `app.shutting_down` then hangs the exit.
        - `http2`: speak HTTP/2 (prior knowledge, in memory) so the app's
          HTTP/2 path runs; default HTTP/1.1.
        """
        if isinstance(app_or_bootstrap, App):
            self._app = app_or_bootstrap
            self._bootstrap = None
            self._app_factory = None
            self._owns_shutdown = owns_shutdown
        else:
            self._app = None
            self._bootstrap = app_or_bootstrap
            self._app_factory = app_factory
            self._owns_shutdown = False
        self.base_url = base_url.rstrip("/") or "http://testserver"
        self.cookies: dict[str, str] = dict(cookies or {})
        self.default_follow_redirects = follow_redirects
        self.default_headers = Headers()
        _merge_headers(self.default_headers, headers)
        self.default_headers.setdefault("user-agent", "stario-testclient")
        self.default_headers.setdefault("accept", "*/*")
        self.exchanges: list[TestExchange] = []
        self.max_redirects = max_redirects
        self.tracer = TestTracer()
        self.compression = (
            compression if compression is not None else CompressionConfig()
        )
        self.requests = requests if requests is not None else RequestPolicy()
        self.request_timeout = request_timeout
        self.http2 = http2
        self._shutdown_timeout = shutdown_timeout
        # One registry for every connection this client opens. Timeouts are
        # off on these protocols, so it never ticks; it holds the Date line.
        self._connections = Connections()
        self._client: Client | None = None
        # What the last drain left running after cancelling it.
        self._stuck: list[str] = []
        self._async_app_cm: AbstractAsyncContextManager[AppRun] | None = None
        self._run: AppRun | None = None
        self._entered = False

    async def __aenter__(self) -> Self:
        if self._entered:
            raise RuntimeError("TestClient is already entered.")
        self.tracer.__enter__()
        try:
            if self._bootstrap is not None:
                self._async_app_cm = aload_run(
                    self._bootstrap, app_factory=self._app_factory, tracer=self.tracer
                )
                self._run = await self._async_app_cm.__aenter__()
                self._app = self._run.app
            now = format_datetime(datetime.now(UTC), usegmt=True).encode("ascii")
            self._connections.pin_date(b"date: " + now + b"\r\n")
            assert self._app is not None
            self._client = _TestClientCore(
                base_url=self.base_url,
                cookies=_TestCookies(self),
                follow_redirects=self.default_follow_redirects,
                max_redirects=self.max_redirects,
                timeout=self.request_timeout,
                max_response_bytes=None,
                transport=_TestTransport(
                    self._app,
                    tracer=self.tracer,
                    compression=self.compression,
                    requests=self.requests,
                    connections=self._connections,
                    http2=self.http2,
                ),
            )
            self._entered = True
            return self
        except BaseException:
            self.tracer.__exit__(None, None, None)
            raise

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        try:
            for protocol in list(self._connections):
                transport = protocol.transport
                if transport is not None and not transport.is_closing():
                    transport.close()
            if self._app is not None:
                # Signal before draining so `while not app.shutting_down`
                # loops exit on their own. Bootstrap teardown signals again —
                # signal_shutdown() is idempotent.
                span, owned = self._begin_shutdown(
                    self._app, failed=exc_type is not None
                )
                cancelled = await self._drain(
                    self._shutdown_timeout, open_span=None if span is None else span.id
                )
                if span is not None:
                    span.attr("server.shutdown.cancelled_tasks", len(cancelled))
                    record_cancelled(span, cancelled)
                    for what in self._stuck:
                        span.event("server.shutdown.still_running", {"what": what})
                    if owned:
                        span.end()
            if self._async_app_cm is not None:
                await self._async_app_cm.__aexit__(exc_type, exc_val, exc_tb)
                self._async_app_cm = None
                self._run = None
                self._app = None
        finally:
            self._entered = False
            self._client = None
            self.tracer.__exit__(exc_type, exc_val, exc_tb)
        if exc_type is None:
            # An error already leaving the block is not masked; the
            # server.shutdown span carries the same facts as events.
            self._raise_stuck()

    def _begin_shutdown(self, app: App, *, failed: bool) -> tuple[Span | None, bool]:
        """Signal shutdown and open `server.shutdown`, like `Server` before its drain.

        Returns the span and whether this client must end it. A bootstrap run
        owns its span; a built `App` gets one here. With `owns_shutdown=False`
        the outer runner signals and records, so there is no span.
        """
        if self._run is not None:
            self._run.begin_shutdown("runtime_failure" if failed else "expected_stop")
            return self._run.span, False
        if not self._owns_shutdown:
            return None, False
        app.signal_shutdown()
        span = self.tracer.create("server.shutdown")
        span.attr(
            "server.shutdown.trigger", "runtime_failure" if failed else "expected_stop"
        )
        span.start()
        return span, True

    async def drain_tasks(self, timeout: float | None = None) -> None:
        """Wait until `app.tasks` is quiet and `tracer` has no open spans.

        Called automatically after hanging up every connection when exiting
        the client context — the client's `shutdown_timeout` applies there.
        `timeout` caps the wait on `app.create_task` work; tasks still
        pending past it are cancelled, like the server's graceful shutdown.
        `None` waits forever. Unsafe to call from work scheduled via
        `app.create_task` (can deadlock).
        """
        await self._drain(timeout)
        self._raise_stuck()

    def _raise_stuck(self) -> None:
        if self._stuck:
            raise RuntimeError(
                "TestClient: still running after cancellation: "
                + ", ".join(self._stuck)
                + ". A handler or task ignored asyncio.CancelledError; let it "
                "propagate (re-raise it after cleanup)."
            )

    async def _drain(
        self, timeout: float | None, *, open_span: UUID | None = None
    ) -> list[str]:
        """`drain_tasks`, returning the names of the tasks it cancelled.

        `open_span` is the `server.shutdown` span the exit holds open while it
        drains; the wait for open spans skips it.
        """
        if not self._entered:
            raise RuntimeError(
                "TestClient must be entered before drain_tasks(). Use `async with TestClient(...)`."
            )
        app = self._app
        if app is None:
            raise RuntimeError(
                "TestClient has no wired app (enter `async with TestClient(...)` before drain_tasks)."
            )
        loop = asyncio.get_running_loop()
        grace = None if timeout is None else max(timeout, 0.0)
        deadline = None if grace is None else loop.time() + grace
        cancelled: list[str] = []
        self._stuck = []
        given_up: set[asyncio.Task[Any]] = set()  # cancelled, still running
        turns = 0
        while True:
            # Poll the set so tasks scheduled while draining still count.
            while True:
                pending = [
                    task
                    for task in app.tasks
                    if not task.done() and task not in given_up
                ]
                if not pending:
                    break
                remaining = None if deadline is None else deadline - loop.time()
                if remaining is not None and remaining <= 0:
                    cancelled += await self._cancel(pending, grace or 0.0)
                    given_up.update(task for task in pending if not task.done())
                    # Spans of what was just cancelled get the grace again.
                    deadline = loop.time() + (grace or 0.0)
                    break
                wait_timeout = 0.05 if remaining is None else min(0.05, remaining)
                await asyncio.wait(
                    pending,
                    timeout=wait_timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            if not self.tracer.has_open_spans(besides=open_span):
                return cancelled
            if deadline is not None and loop.time() >= deadline:
                # A handler still running after its exchange ended (one that
                # ignored cancellation): leave, and say so.
                self._stuck.append("a request span that never ended")
                return cancelled
            # Spans usually close within a few loop turns; past those, wait
            # on a timer so virtual time can move to the deadline.
            turns += 1
            await asyncio.sleep(0 if turns < 100 else 0.05)

    async def _cancel(
        self, pending: list[asyncio.Task[Any]], grace: float
    ) -> list[str]:
        """Cancel `pending`; wait `grace` for them; note any that ignore it."""
        names = [task_name(task) for task in pending]
        for task in pending:
            task.cancel()
        if grace > 0:
            await asyncio.wait(pending, timeout=grace)
        for task in pending:
            if not task.done():
                self._stuck.append(f"task {task_name(task)!r}")
        return names

    @property
    def app(self) -> App:
        """The running `App` (available inside `async with TestClient(...)`)."""
        if not self._entered:
            raise RuntimeError(
                "TestClient must be used as an async context manager. "
                "Use `async with TestClient(...) as client:` before calling request helpers."
            )
        if self._app is None:
            raise RuntimeError(
                "TestClient was given a bootstrap function but is not inside `async with TestClient(...)`. "
                "Enter the context manager before calling await .get() / .post() / …."
            )
        return self._app

    # --- requests ------------------------------------------------------

    def _prepare(
        self, url: str, headers: HeaderMap | None, content: Any = None
    ) -> tuple[Client, str, Headers]:
        """The client, the URL, and the defaults merged with this call's headers."""
        client = self._client
        if client is None or not self._entered:
            raise RuntimeError(
                "TestClient must be used as an async context manager. "
                "Use `async with TestClient(...) as client:` before calling request helpers."
            )
        # 5.9 read these on every request, so an assignment between calls
        # counts. The client is frozen once open: set them under its guard.
        object.__setattr__(client, "base_url", self.base_url)
        object.__setattr__(client, "max_redirects", self.max_redirects)
        merged = Headers()
        _merge_headers(merged, self.default_headers)
        _merge_headers(merged, headers)
        streamed = content is not None and not isinstance(content, (bytes, str))
        if "content-length" in merged and not streamed:
            # 5.9 replaced it with the body's length (or removed it). A
            # streamed body may declare its length, as on stario.Client.
            merged.remove("content-length")
            warn_deprecated(
                "A 'content-length' header on a TestClient request",
                "leave it out, the client writes it from the body (in 6.0 it "
                "raises ValueError, as on stario.Client)",
            )
        if "transfer-encoding" in merged and not self.http2:
            # Sent as given, as in 5.9 (`_TestTransport._start_h1`). Over
            # HTTP/2, which 5.9 did not speak, it raises as on stario.Client.
            warn_deprecated(
                "A 'transfer-encoding' header on a TestClient request",
                "leave it out, the client frames the body itself (5.9 sent it "
                "and the app answered 400; in 6.0 it raises ValueError, as on "
                "stario.Client)",
            )
        return client, url, merged

    @asynccontextmanager
    async def stream(
        self,
        method: str,
        url: str,
        *,
        params: QueryParamInput | None = None,
        headers: HeaderMap | None = None,
        cookies: CookieMap | None = None,
        json: Any | None = None,
        data: FormData | bytes | str | None = None,
        files: FileData | None = None,
        content: bytes | str | None = None,
        timeout: float | None = None,
    ) -> AsyncGenerator[TestStreamResponse]:
        """Start a request and yield `TestStreamResponse` once headers are available.

        Does not follow redirects (inspect `Location` yourself). Leaving the
        block hangs up this connection and waits for the handler coroutine,
        up to the deadline (then it is cancelled).
        `timeout` caps the whole exchange, including body iteration after
        headers. Known `Content-Encoding`s are decoded as the body arrives.
        """
        client, url, merged = self._prepare(url, headers, content)
        async with client.stream(
            method,
            url,
            params=params,
            headers=merged,
            cookies=cookies,
            json=json,
            data=data,
            files=files,
            content=content,
            follow_redirects=False,
            timeout=self.request_timeout if timeout is None else timeout,
        ) as response:
            yield TestStreamResponse._of(
                response, _app_body(response), _client_request(response.request)
            )

    async def request(
        self,
        method: str,
        url: str,
        *,
        params: QueryParamInput | None = None,
        headers: HeaderMap | None = None,
        cookies: CookieMap | None = None,
        json: Any | None = None,
        data: FormData | bytes | str | None = None,
        files: FileData | None = None,
        content: bytes | str | None = None,
        follow_redirects: bool | None = None,
        timeout: float | None = None,
    ) -> TestResponse:
        """Issue an arbitrary HTTP method and return a fully buffered `TestResponse`.

        Each hop returns once its handler has finished, so post-response work
        in the handler is done (`app.create_task` work is not; see
        `drain_tasks`).
        """
        client, url, merged = self._prepare(url, headers, content)
        hops: list[Response] = []
        token = _HOPS.set(hops)
        try:
            response = await client.request(
                method,
                url,
                params=params,
                headers=merged,
                cookies=cookies,
                json=json,
                data=data,
                files=files,
                content=content,
                follow_redirects=(
                    self.default_follow_redirects
                    if follow_redirects is None
                    else follow_redirects
                ),
                timeout=self.request_timeout if timeout is None else timeout,
            )
        except BaseException:
            # A chain that fails (too many redirects, a timeout): the hops
            # read so far are recorded before the error goes on, as in 5.9.
            self._record(hops)
            raise
        finally:
            _HOPS.reset(token)
        history = self._record(response.history)
        result = TestResponse._of(
            response, _app_body(response), _client_request(response.request)
        )
        result.history = list(history)
        self.exchanges.append(TestExchange(request=result.request, response=result))
        return result

    def _record(self, hops: list[Response]) -> list[TestResponse]:
        """Record redirect hops in `exchanges`, each with the hops before it."""
        history: list[TestResponse] = []
        for hop in hops:
            converted = TestResponse._of(
                hop, _app_body(hop), _client_request(hop.request)
            )
            converted.history = list(history)
            history.append(converted)
            self.exchanges.append(
                TestExchange(request=converted.request, response=converted)
            )
        return history

    # --- Shortcuts: same `**kwargs` as `request` ---

    async def get(self, url: str, **kwargs: Any) -> TestResponse:
        return await self.request("GET", url, **kwargs)

    async def query(self, url: str, **kwargs: Any) -> TestResponse:
        return await self.request("QUERY", url, **kwargs)

    async def head(self, url: str, **kwargs: Any) -> TestResponse:
        return await self.request("HEAD", url, **kwargs)

    async def post(self, url: str, **kwargs: Any) -> TestResponse:
        return await self.request("POST", url, **kwargs)

    async def put(self, url: str, **kwargs: Any) -> TestResponse:
        return await self.request("PUT", url, **kwargs)

    async def patch(self, url: str, **kwargs: Any) -> TestResponse:
        return await self.request("PATCH", url, **kwargs)

    async def delete(self, url: str, **kwargs: Any) -> TestResponse:
        return await self.request("DELETE", url, **kwargs)

    async def options(self, url: str, **kwargs: Any) -> TestResponse:
        return await self.request("OPTIONS", url, **kwargs)
