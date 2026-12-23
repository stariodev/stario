"""`Client`: policy (base URL, headers, deadlines, redirects, cookies, limits).

Connections are the transport's business; the client builds requests, runs
them through its middleware to the transport, follows redirects, keeps the
cookie jar and reads bodies under `max_response_bytes`.
"""

from __future__ import annotations

import sys
from asyncio import get_running_loop
from collections.abc import AsyncGenerator, AsyncIterable, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import timedelta
from math import isfinite
from types import TracebackType
from typing import TYPE_CHECKING, Any, Self
from urllib.parse import urljoin, urlsplit

from stario import __version__
from stario.http.client._cookies import (
    CookieJar,
    CookieStore,
    apply_set_cookie,
    serialize_cookie_header,
)
from stario.http.client._encode import (
    CookieMap,
    FileData,
    FormData,
    HeaderMap,
    QueryParamInput,
    encode_request_body,
    expand_pairs,
)
from stario.http.client._errors import ClientError, ProtocolError
from stario.http.client._models import Request, Response, origin_of
from stario.http.client._url import (
    absolute_url,
    build_url,
    join_url,
    shown_url,
    url_prefix,
)
from stario.http.headers import Headers
from stario.http.sharing import bootstrap_loops
from stario_cython.client import split_plain
from stario_cython.exchange import (
    FREE_THREADED,
    Shared,
    freeze,
    freeze_code,
    freeze_owned,
    new_shared,
)

if TYPE_CHECKING:
    from stario.http.client._transport import ClientMiddleware, Send


def _keep[T](value: T) -> T:
    return value


DEFAULT_TIMEOUT = 30.0
DEFAULT_MAX_REDIRECTS = 10
DEFAULT_MAX_RESPONSE_BYTES = 10 * 1024 * 1024

type RedirectRule = bool | Callable[[Request, list[Response]], bool]


class _Unset:
    __slots__ = ()

    def __repr__(self) -> str:
        return "UNSET"


# Immortal on a free-threaded build: every loop's requests read it.
UNSET: Any = new_shared(_Unset)

# Dropped from a redirect that leaves the origin.
if TYPE_CHECKING:
    from typing import TypedDict, Unpack

    class RequestKeywords(TypedDict, total=False):
        """The keywords of `Client.request` after `method` and `url` (for the shortcuts)."""

        params: QueryParamInput | None
        headers: HeaderMap | None
        cookies: CookieMap | None
        json: Any | None
        data: FormData | bytes | str | None
        files: FileData | None
        content: bytes | str | AsyncIterable[bytes] | None
        follow_redirects: RedirectRule | None
        timeout: float | None
        stall_timeout: float | None
        span: Any

    class DeriveKeywords(TypedDict, total=False):
        """The policy keywords `Client.derive` accepts."""

        base_url: str
        headers: HeaderMap | None
        params: QueryParamInput | None
        timeout: float | None
        stall_timeout: float | None
        follow_redirects: RedirectRule
        max_redirects: int
        cookies: bool | CookieStore | None
        max_response_bytes: int | None
        middleware: Sequence[ClientMiddleware]
        transport: Send | None
        shared: bool | None


HOP_BODY_BYTES = 2048  # Go's maxBodySlurpSize
_CREDENTIAL_HEADERS = ("authorization", "cookie", "proxy-authorization")
USER_AGENT = freeze(f"stario/{__version__}")


def _check_timeout(name: str, value: float | None) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite number greater than 0, or None.")
    if not (isfinite(value) and value > 0):
        raise ValueError(f"{name} must be a finite number greater than 0, or None.")
    return value


def _check_non_negative_int(name: str, value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int 0 or more.")
    if value < 0:
        raise ValueError(f"{name} must be 0 or more.")
    return value


def _check_optional_non_negative_int(name: str, value: int | None) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int 0 or more, or None.")
    if value < 0:
        raise ValueError(f"{name} must be 0 or more, or None.")
    return value


def _merge_headers(target: Headers, incoming: HeaderMap | None) -> None:
    """Merge fields into `target`; later values replace earlier ones for the same name."""
    if incoming is None:
        return
    if isinstance(incoming, Headers):
        target.merge(incoming)
        return
    for name, value in incoming.items():
        target.set(name, value)


def is_shared(shared: bool | None) -> bool:
    """Whether an object built now is made immortal for several event loops.

    Only on a free-threaded build. `None` (the default) means: while the
    server's bootstrap runs for more than one worker loop
    (`STARIO_THREADS>1`), which is where a `Client` is opened. `True` asks
    for it anywhere (event loops in threads of your own), `False` never.
    """
    if not FREE_THREADED or shared is False:
        return False
    return shared is True or bootstrap_loops() > 1


class Client(metaclass=Shared):
    """An HTTP client: one per outside service, opened in bootstrap.

    ```python
    async with Client(base_url="https://api.example.com", headers={"x-api-key": key}) as api:
        response = await api.get("/books", params={"q": q})
    ```

    - `base_url`: requests then take a path (and query) under it, never a
      URL: the base's scheme, host and port always hold. Without it, pass
      absolute http(s) URLs.
    - `headers`, `params`: merged into every request to the base origin; a
      redirect that leaves the origin does not carry them.
    - `timeout`: seconds for one whole exchange (redirects and body
      included; default 30 s); `None` means none. The connect deadline is
      the transport's `connect_timeout` (10 s).
    - `stall_timeout`: the longest gap between bytes (default: no limit).
    - `follow_redirects`: off by default; `True`, or a function
      `(next_request, history) -> bool`. `max_redirects` (10) counts the redirects
      followed, as httpx does (Go stops after 10 requests, 9 redirects).
    - `cookies`: `True` for a jar in memory, or a `CookieJar`; none by default.
      (Any object with `cookies_for` and `store`, as `CookieJar` has, works.)
    - `max_response_bytes`: the largest whole body, counted decoded (default
      10 MiB); `None` means no limit. Streams are not limited.
    - `middleware`: `ClientMiddleware` functions; the first runs first.
    - `transport`: where requests go (`AppTransport(app)` for an app in
      memory). A transport passed in is shared, so this client does not
      close it.
    - `shared`: whether several event loops call this client at once. By
      default, when it is opened in the bootstrap of a server with
      `STARIO_THREADS>1`. On a free-threaded build a shared client, the
      transport it makes and the settings they hold become immortal (never
      freed), so that the loops do not contend for their reference counts;
      open it once, not per request. Elsewhere it changes nothing.

    Policy is fixed when the client opens: setting it afterwards raises;
    `derive()` makes a client with other policy.
    """

    __module__ = "stario.http.client"  # the public path: repr, tracebacks, pickle

    def __init__(
        self,
        *,
        base_url: str = "",
        headers: HeaderMap | None = None,
        params: QueryParamInput | None = None,
        timeout: float | None = DEFAULT_TIMEOUT,
        stall_timeout: float | None = None,
        follow_redirects: RedirectRule = False,
        max_redirects: int = DEFAULT_MAX_REDIRECTS,
        cookies: bool | CookieStore | None = None,
        max_response_bytes: int | None = DEFAULT_MAX_RESPONSE_BYTES,
        middleware: Sequence[ClientMiddleware] = (),
        transport: Send | None = None,
        shared: bool | None = None,
    ) -> None:
        self._shared = is_shared(shared)
        # Settings every loop reads on every request: immortal copies when shared.
        keep = freeze if self._shared else _keep
        if base_url:
            if "?" in base_url or "#" in base_url:
                raise ValueError(
                    f"base_url {shown_url(base_url)!r} holds a query or a fragment, which would "
                    "be dropped; pass query parameters with params= instead."
                )
            build_url(base_url, "/")  # fails early on a bad base URL
        self.base_url = keep(base_url)
        self._prefix = keep(url_prefix(base_url)) if base_url else ""
        default_headers = Headers()
        _merge_headers(default_headers, headers)
        # Kept as pairs: a Headers object is not shared between requests.
        self._headers: tuple[tuple[bytes, bytes], ...] = keep(
            tuple(default_headers.unsafe_items())
        )
        # An immutable copy: the caller's dict may change later, or on another
        # thread while a request reads it.
        self.params: tuple[tuple[str, str], ...] | None = (
            keep(tuple(expand_pairs(params))) if params is not None else None
        )
        timeout = _check_timeout("timeout", timeout)
        stall_timeout = _check_timeout("stall_timeout", stall_timeout)
        max_redirects = _check_non_negative_int("max_redirects", max_redirects)
        max_response_bytes = _check_optional_non_negative_int(
            "max_response_bytes", max_response_bytes
        )
        self.timeout = keep(timeout)
        self.stall_timeout = keep(stall_timeout)
        self.follow_redirects = follow_redirects
        self.max_redirects = keep(max_redirects)
        if cookies is True:
            cookie_store: CookieStore | None = (
                new_shared(CookieJar) if self._shared else CookieJar()
            )
        elif cookies is None or cookies is False:
            cookie_store = None
        else:
            if not (
                callable(getattr(cookies, "cookies_for", None))
                and callable(getattr(cookies, "store", None))
            ):
                raise TypeError(
                    "cookies= must be None, bool, CookieJar, or an object with "
                    "cookies_for() and store() methods."
                )
            cookie_store = cookies
        self.cookies: CookieStore | None = cookie_store
        self.max_response_bytes = keep(max_response_bytes)
        self.middleware: tuple[ClientMiddleware, ...] = keep(tuple(middleware))
        self._owns_transport = transport is None
        if transport is not None:
            self.transport: Send = transport
        else:
            from stario.http.client._transport import Transport

            self.transport = Transport(shared=self._shared)
        # The in-memory pair never leaves the process: a secure channel. Its
        # module is not imported here (it loads the server), and a transport
        # cannot be an `AppTransport` while that module was never loaded.
        app_module = sys.modules.get("stario.http.client._memory")
        self._memory = app_module is not None and isinstance(
            transport, app_module.AppTransport
        )
        send = self.transport
        for wrap in reversed(self.middleware):
            inner, send = send, wrap(send)
            if self._shared:  # every layer is called by every loop
                _freeze_layer(send, inner)
        self._send = send
        self._closed = False

    # Set by the `Shared` metaclass once construction is done (a subclass's
    # `__init__` included): from then on the client refuses changes.
    _open = False

    def __setattr__(self, name: str, value: Any) -> None:
        if self._open and name != "_closed":
            raise AttributeError(_fixed(name))
        object.__setattr__(self, name, value)

    def __delattr__(self, name: str) -> None:
        if self._open:
            raise AttributeError(_fixed(name))
        object.__delattr__(self, name)

    def derive(self, **changes: Unpack[DeriveKeywords]) -> Client:
        """A client with other policy on the same transport (one set of connections).

        `shared` is decided again for the new client (by default: only in
        the bootstrap of a server with several worker loops), so a client
        derived per request is never made immortal.
        """
        copied_headers = Headers()
        for k, v in self._headers:
            copied_headers.unsafe_add(k, v)
        settings: dict[str, Any] = {
            "base_url": self.base_url,
            "headers": copied_headers,
            "params": self.params,
            "timeout": self.timeout,
            "stall_timeout": self.stall_timeout,
            "follow_redirects": self.follow_redirects,
            "max_redirects": self.max_redirects,
            "cookies": self.cookies,
            "max_response_bytes": self.max_response_bytes,
            "middleware": self.middleware,
            "transport": self.transport,
            "shared": None,
        }
        unknown = set(changes) - set(settings)
        if unknown:
            raise TypeError(f"derive() got unknown settings: {sorted(unknown)}")
        settings.update(changes)
        return Client(**settings)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Refuse new requests; close the transport if this client made it."""
        self._closed = True
        if self._owns_transport:
            aclose = getattr(self.transport, "aclose", None)
            if aclose is not None:
                await aclose()

    def __repr__(self) -> str:
        where = self.base_url or "(no base_url)"
        stats = getattr(self.transport, "stats", None)
        if stats is not None:
            loops, n_open, n_idle = stats()
            return f"<Client {where} loops={loops} connections={n_open} idle={n_idle}>"
        return f"<Client {where}>"

    # -- building ---------------------------------------------------------------

    def build_request(
        self,
        method: str,
        url: str,
        *,
        params: QueryParamInput | None = None,
        headers: HeaderMap | None = None,
        json: Any | None = None,
        data: FormData | bytes | str | None = None,
        files: FileData | None = None,
        content: bytes | str | AsyncIterable[bytes] | None = None,
        timeout: float | None = UNSET,
        stall_timeout: float | None = UNSET,
        span: Any = None,
    ) -> Request:
        """The `Request` a method call would send (cookies are added per hop)."""
        if json is not None and any(v is not None for v in (data, files, content)):
            raise ValueError("Use only one of `json`, `data`, `files`, or `content`.")
        if files is not None and content is not None:
            raise ValueError(
                "Use `files` with optional form `data`, not raw `content`."
            )
        request_headers = Headers()
        for name, value in self._headers:
            request_headers.unsafe_add(name, value)
        _merge_headers(request_headers, headers)
        body: bytes | AsyncIterable[bytes] | None
        if content is not None and not isinstance(content, (bytes, str)):
            body, content_type = content, None
        else:
            body, content_type = encode_request_body(
                json=json, data=data, files=files, content=content
            )
        if content_type is not None and "content-type" not in request_headers:
            request_headers.set("content-type", content_type)
        request_headers.setdefault("user-agent", USER_AGENT)
        return Request(
            method.upper(),
            self._url(url, (self.params, params)),
            headers=request_headers,
            content=body if body != b"" else None,
            timeout=(
                self.timeout if timeout is UNSET else _check_timeout("timeout", timeout)
            ),
            stall_timeout=(
                self.stall_timeout
                if stall_timeout is UNSET
                else _check_timeout("stall_timeout", stall_timeout)
            ),
            span=span,
        )

    def _url(self, url: str, params: Sequence[QueryParamInput | None]) -> str:
        if not self.base_url:
            return absolute_url(url, params)
        return join_url(self.base_url, self._prefix, url, params)

    # -- sending ----------------------------------------------------------------

    async def send(self, request: Request) -> Response:
        """Run `request` through the middleware to the transport.

        No redirects and no cookies; the body is not read. Read it with
        `await response.body()` and end it with `await response.aclose()`.
        """
        if self._closed:
            raise ClientError(
                "This client is closed.",
                help_text="Open the client in bootstrap and keep it open while handlers use it.",
            )
        if request.deadline is None and request.timeout is not None:
            request.deadline = get_running_loop().time() + request.timeout
        return await self._send(request)

    def _secure(self, url: str) -> bool:
        return self._memory or url.startswith("https:")

    async def _hop(
        self, request: Request, cookies: dict[str, str], caller_cookie: str | None
    ) -> Response:
        """One request on the wire: cookie header in, `Set-Cookie` stored."""
        if self.cookies is None and not cookies:
            if caller_cookie:
                request.headers.set("cookie", caller_cookie)
            return await self.send(request)
        plain = split_plain(request.url)
        if plain is not None:
            host = plain[1]
            raw_target = plain[4]
            q = raw_target.find(b"?")
            path = (raw_target[:q] if q >= 0 else raw_target).decode("ascii") or "/"
        else:
            parts = urlsplit(request.url)
            host = parts.hostname or ""
            path = parts.path or "/"
        secure = self._secure(request.url)
        pairs: list[tuple[str, str]] = []
        if self.cookies is not None:
            jar_pairs = self.cookies.cookies_for(host, path, secure)
            if cookies:
                replaced: set[str] = set()
                for name, val in jar_pairs:
                    if name in cookies:
                        if name not in replaced:
                            pairs.append((name, cookies[name]))
                            replaced.add(name)
                    else:
                        pairs.append((name, val))
                for name, val in cookies.items():
                    if name not in replaced:
                        pairs.append((name, val))
            else:
                pairs.extend(jar_pairs)
        elif cookies:
            pairs.extend(cookies.items())
        value = serialize_cookie_header(pairs) if pairs else ""
        if caller_cookie:
            value = f"{caller_cookie}; {value}" if value else caller_cookie
        if value:
            request.headers.set("cookie", value)
        response = await self.send(request)
        if self.cookies is not None:
            self.cookies.store(
                host, path, secure, response.headers.getlist("set-cookie")
            )
        return response

    def _update_call_cookies(self, cookies: dict[str, str], response: Response) -> None:
        """A redirect on the same origin: its `Set-Cookie` lines change the
        cookies of this call (never stored)."""
        parts = urlsplit(response.url)
        apply_set_cookie(
            cookies,
            response.headers.getlist("set-cookie"),
            parts.hostname or "",
            parts.path or "/",
            self._secure(response.url),
        )

    def _leaves_origin(self, url: str, target: str) -> bool:
        return origin_of(url) != origin_of(target)

    def _next_request(
        self, request: Request, response: Response, call_headers: Headers | None
    ) -> Request | None:
        """The request a redirect asks for, or None when the rules say stop.

        Leaving the origin, only the headers the caller passed on this call
        go along (the client's defaults belong to its base origin), and never
        `Authorization`, `Cookie` or `Proxy-Authorization`. A later hop back
        to the origin the call started at gets the defaults and the call's
        headers again.
        """
        location = response.headers.get("location") or ""
        try:
            target = absolute_url(urljoin(request.url, location))
        except ValueError:
            return None  # not http(s), credentials, or garbage: not followed
        if request.url.startswith("https:") and target.startswith("http:"):
            return None
        method, content = request.method, request.content
        status = response.status_code
        # Go's rule (client.go redirectBehavior): 301 and 302 turn any method
        # but GET and HEAD into a GET with no body, so a PUT body never follows
        # a 302 to another origin. 303 turns any method but HEAD into a GET.
        # QUERY is safe and idempotent: on 301 and 302 it keeps its method and
        # a bytes body (a GET would be another request); a 303 still makes it
        # a GET.
        if status in (301, 302, 303):
            if status == 303:
                if method != "HEAD":
                    method = "GET"
            elif method not in ("GET", "HEAD", "QUERY"):
                method = "GET"
            if method != "QUERY":
                content = None
        if content is not None and not isinstance(content, bytes):
            return None  # a streamed body cannot be sent again
        if self._leaves_origin(request.url, target):
            headers = Headers()
            first = request.first_url or request.url
            if origin_of(target) == origin_of(first):
                # Back at the origin the call started at: the client's
                # default headers and the call's own go again, as on the
                # first request (and as `bearer` adds its token again).
                for name, value in self._headers:
                    headers.unsafe_add(name, value)
                if call_headers is not None:
                    headers.merge(call_headers)
                headers.remove("cookie")  # the call's cookies stayed behind
            else:
                if call_headers is not None:
                    headers.merge(call_headers)
                for name in _CREDENTIAL_HEADERS:
                    headers.remove(name)
            content_type = request.headers.get("content-type")
            if content is not None and content_type is not None:
                headers.setdefault("content-type", content_type)
            headers.setdefault("user-agent", USER_AGENT)
        else:
            headers = request.headers.copy()
            headers.remove("cookie")  # set again for the new URL
        if content is None:
            headers.remove("content-type")
            headers.remove(
                "content-length"
            )  # a declared stream length went with the body
        return Request(
            method,
            target,
            headers=headers,
            content=content,
            timeout=request.timeout,
            stall_timeout=request.stall_timeout,
            deadline=request.deadline,
            span=request.span,
            first_url=request.first_url or request.url,
        )

    async def _follow(
        self,
        request: Request,
        follow: RedirectRule,
        cookies: CookieMap | None,
        call_headers: Headers | None,
        *,
        whole: bool,
    ) -> Response:
        loop = get_running_loop()
        started = loop.time()
        if request.deadline is None and request.timeout is not None:
            request.deadline = started + request.timeout
        # Cookies given for this call: sent with every hop on the same host,
        # updated by the responses' Set-Cookie, never stored.
        call_cookies = dict(cookies) if cookies else {}
        caller_cookie = (
            ("; ".join(request.headers.getlist("cookie")) or None)
            if "cookie" in request.headers
            else None
        )
        history: list[Response] = []
        response: Response | None = None
        try:
            while True:
                hop = request
                response = await self._hop(hop, call_cookies, caller_cookie)
                response.history = list(history)
                nxt = (
                    self._next_request(hop, response, call_headers)
                    if follow and response.is_redirect
                    else None
                )
                if (
                    nxt is not None
                    and callable(follow)
                    and not follow(nxt, [*history, response])
                ):
                    nxt = None
                if nxt is None:
                    if whole:
                        await self._read_whole(response)
                    response.elapsed = timedelta(seconds=loop.time() - started)
                    return response
                # The hop is read before the limit is checked, as Go does.
                await self._slurp(response)
                response.elapsed = timedelta(seconds=loop.time() - started)
                self._hop_read(response)
                if len(history) >= self.max_redirects:
                    raise ClientError(
                        f"Too many redirects. Exceeded configured limit of {self.max_redirects}.",
                        # Without the query: it may carry a key.
                        context={"url": hop.url.partition("?")[0]},
                        help_text="Raise max_redirects, or pass follow_redirects=False to see the redirect.",
                    )
                history.append(response)
                if self._leaves_origin(hop.url, nxt.url):
                    call_cookies, caller_cookie = {}, None
                else:
                    self._update_call_cookies(call_cookies, response)
                request = nxt
                response = None
        except TimeoutError as exc:
            if response is not None:
                await response._abort()
            if exc.args:
                raise
            raise self._timeout_error(request, response) from None
        except BaseException:
            if response is not None:
                await response._abort()
            raise

    async def _slurp(self, response: Response) -> None:
        """Read a hop's body if it ends within 2 KiB; else close the hop.

        HTTP/1.1 closes the connection, HTTP/2 resets the stream. The hop's
        content in `history` is then empty. A read that fails (`ProtocolError`)
        is ignored the same way.
        """
        if response._content is not None:
            await response._finish()
            return
        parts: list[bytes] = []
        size = 0
        try:
            while (piece := await response._next_piece()) is not None:
                size += len(piece)
                if size > HOP_BODY_BYTES:
                    response._content = b""
                    await response.aclose()
                    return
                parts.append(piece)
        except ProtocolError:
            # As in Go, a hop body that is corrupt, cut short or not closed
            # with close_notify does not fail the call; only its connection
            # (or HTTP/2 stream) ends, never to be used again.
            response._content = b""
            await response._abort()
            return
        response._content = parts[0] if len(parts) == 1 else b"".join(parts)
        await response._finish()

    def _timeout_error(
        self, request: Request, response: Response | None
    ) -> TimeoutError:
        status = response.status_code if response is not None else "no headers"
        return TimeoutError(
            f"No complete response within {request.timeout}s ({status} so far)."
        )

    def _hop_read(self, response: Response) -> None:
        """Hook: a redirect hop was read (`TestClient` records it)."""

    async def _read_whole(self, response: Response) -> None:
        response._content = await response._read(self.max_response_bytes)
        await response._finish()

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
        content: bytes | str | AsyncIterable[bytes] | None = None,
        follow_redirects: RedirectRule | None = None,
        timeout: float | None = UNSET,
        stall_timeout: float | None = UNSET,
        span: Any = None,
    ) -> Response:
        """Send a request and return the response with its body read.

        `timeout` covers the whole exchange, `stall_timeout` the longest gap
        between bytes (both default to the client's).
        """
        request = self.build_request(
            method,
            url,
            params=params,
            headers=headers,
            json=json,
            data=data,
            files=files,
            content=content,
            timeout=timeout,
            stall_timeout=stall_timeout,
            span=span,
        )
        follow = self.follow_redirects if follow_redirects is None else follow_redirects
        if span is None:
            return await self._follow(
                request, follow, cookies, _headers_of(headers), whole=True
            )
        step = span.step(
            "client.request",
            {"http.method": request.method, "url.path": request.path},
        )
        step.start()
        # The transport puts its events (DNS, connect, TLS, reuse, first
        # byte) on the request's own step.
        request.span = step
        try:
            response = await self._follow(
                request, follow, cookies, _headers_of(headers), whole=True
            )
        except BaseException as exc:
            step.exception(exc)
            step.end()
            raise
        step.attrs(
            {
                "http.status_code": response.status_code,
                "http.version": response.http_version,
                "http.response.bytes": len(response.content),
            }
        )
        step.end()
        return response

    def stream(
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
        content: bytes | str | AsyncIterable[bytes] | None = None,
        follow_redirects: RedirectRule | None = None,
        timeout: float | None = UNSET,
        stall_timeout: float | None = UNSET,
        span: Any = None,
    ) -> AbstractAsyncContextManager[Response]:
        """Yield the response at its headers; read the body inside the block.

        Leaving the block (or cancelling the task) ends the exchange; on
        HTTP/1.1 the connection closes. `timeout` covers the whole block's
        reading, `stall_timeout` each gap between bytes.
        """
        return _StreamBlock(
            self._stream(
                method,
                url,
                params=params,
                headers=headers,
                cookies=cookies,
                json=json,
                data=data,
                files=files,
                content=content,
                follow_redirects=follow_redirects,
                timeout=timeout,
                stall_timeout=stall_timeout,
                span=span,
            )
        )

    @asynccontextmanager
    async def _stream(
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
        content: bytes | str | AsyncIterable[bytes] | None = None,
        follow_redirects: RedirectRule | None = None,
        timeout: float | None = UNSET,
        stall_timeout: float | None = UNSET,
        span: Any = None,
    ) -> AsyncGenerator[Response]:
        """The generator behind `stream`."""
        request = self.build_request(
            method,
            url,
            params=params,
            headers=headers,
            json=json,
            data=data,
            files=files,
            content=content,
            timeout=timeout,
            stall_timeout=stall_timeout,
            span=span,
        )
        follow = self.follow_redirects if follow_redirects is None else follow_redirects
        step = None
        if span is not None:
            step = span.step(
                "client.request",
                {"http.method": request.method, "url.path": request.path},
            )
            step.start()
            request.span = step
        try:
            response = await self._follow(
                request, follow, cookies, _headers_of(headers), whole=False
            )
        except BaseException as exc:
            if step is not None:
                step.exception(exc)
                step.end()
            raise
        if step is not None:
            step.attrs(
                {
                    "http.status_code": response.status_code,
                    "http.version": response.http_version,
                }
            )
        try:
            yield response
        except BaseException as exc:
            await response._abort()
            formatted: TimeoutError | None = None
            if isinstance(exc, TimeoutError) and not exc.args:
                formatted = self._timeout_error(request, response)
            if step is not None:
                step.exception(formatted if formatted is not None else exc)
                step.end()
            if formatted is not None:
                raise formatted from None
            raise
        await response.aclose()
        if step is not None:
            step.end()

    # --- Shortcuts: the keyword arguments of `request`, checked by the type checker ---

    async def get(self, url: str, **kwargs: Unpack[RequestKeywords]) -> Response:
        return await self.request("GET", url, **kwargs)

    async def query(self, url: str, **kwargs: Unpack[RequestKeywords]) -> Response:
        return await self.request("QUERY", url, **kwargs)

    async def head(self, url: str, **kwargs: Unpack[RequestKeywords]) -> Response:
        return await self.request("HEAD", url, **kwargs)

    async def post(self, url: str, **kwargs: Unpack[RequestKeywords]) -> Response:
        return await self.request("POST", url, **kwargs)

    async def put(self, url: str, **kwargs: Unpack[RequestKeywords]) -> Response:
        return await self.request("PUT", url, **kwargs)

    async def patch(self, url: str, **kwargs: Unpack[RequestKeywords]) -> Response:
        return await self.request("PATCH", url, **kwargs)

    async def delete(self, url: str, **kwargs: Unpack[RequestKeywords]) -> Response:
        return await self.request("DELETE", url, **kwargs)

    async def options(self, url: str, **kwargs: Unpack[RequestKeywords]) -> Response:
        return await self.request("OPTIONS", url, **kwargs)


_SCALARS = (int, float, bool, type(None))


def _small_value(value: Any) -> bool:
    """An exact, small immutable builtin: freezing it costs a few bytes.

    A large value (a 10 MB `bytes`, a long tuple) or a subclass is left as
    it is: a middleware may rebind it, and it must stay free to go.
    """
    kind = type(value)
    if kind in _SCALARS:
        return True
    if kind is str or kind is bytes:
        return len(value) <= 256
    if kind is tuple:
        return len(value) <= 16 and all(_small_value(item) for item in value)
    return False


def _freeze_layer(send: Any, inner: Any) -> None:
    """A middleware layer of a shared client: every loop calls it.

    `freeze_owned` immortalizes the newly built wrapper function and its
    closure cells when this thread owns them with no shared or weakref flags.
    What a cell holds is frozen only when it is the layer below (`inner`) or a
    small immutable value: a middleware may keep state in a `nonlocal` and
    rebind it later, and that state must stay free to go.
    """
    freeze_owned(send)
    for cell in getattr(send, "__closure__", None) or ():
        freeze_owned(cell)
        try:
            contents = cell.cell_contents
        except ValueError:  # an empty cell
            continue
        if contents is inner or _small_value(contents):
            freeze_owned(contents)


def bearer(token: str | Callable[[], str]) -> ClientMiddleware:
    """Client middleware: `authorization: Bearer <token>` for the call's own origin.

    ```python
    Client(base_url="https://api.example.com", middleware=[bearer(key)])
    ```

    `token` is the token, or a function that returns the current one (for a
    token that is refreshed; it runs on every request, so keep it cheap and
    safe to call from every event loop). The header is not added to a
    request that a redirect took to another origin (`request.left_origin`),
    and a caller's own `authorization` header is kept.

    A token that never changes can also go in `Client(headers=...)`: default
    headers are not sent to another origin either.
    """

    def wrap(send: Send) -> Send:
        async def with_token(request: Request) -> Response:
            if not request.left_origin and "authorization" not in request.headers:
                value = token if isinstance(token, str) else token()
                request.headers.set("authorization", f"Bearer {value}")
            return await send(request)

        return with_token

    return wrap


bearer.__module__ = "stario.http.client"


# What `derive()` takes.
_DERIVE = frozenset(
    {
        "base_url", "headers", "params", "timeout", "stall_timeout",
        "follow_redirects", "max_redirects", "cookies", "max_response_bytes",
        "middleware", "transport", "shared",
    }
)  # fmt: skip


def _fixed(name: str) -> str:
    """Why `client.<name>` cannot be set or deleted, and what to do instead."""
    public = name.lstrip("_")
    if public in _DERIVE:
        hint = f"Use client.derive({public}=...) for a client with other policy."
    else:
        hint = (
            "Keep your own state on your own object. To fake requests in a "
            "test, pass transport=AppTransport(app) (or any async function "
            "taking a Request) to the Client, or patch the class: "
            f"mock.patch.object(Client, {name!r}, ...)."
        )
    return (
        f"Client.{name} cannot be changed once the client is open: every event "
        f"loop may read it. {hint}"
    )


class _StreamBlock:
    """`client.stream(...)`: the block's exit checks the loop before it ends
    the exchange, so an exit from another loop is refused and the owner's
    own exit still closes the response."""

    __slots__ = ("_block", "_response")

    def __init__(self, block: AbstractAsyncContextManager[Response]) -> None:
        self._block = block
        self._response: Response | None = None

    async def __aenter__(self) -> Response:
        self._response = await self._block.__aenter__()
        return self._response

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool | None:
        if self._response is not None:
            self._response._check_loop(True)
        return await self._block.__aexit__(exc_type, exc, tb)


def _headers_of(headers: HeaderMap | None) -> Headers | None:
    """The headers the caller passed on one call, as `Headers` (or None)."""
    if headers is None:
        return None
    out = Headers()
    _merge_headers(out, headers)
    return out


freeze_code(globals())
