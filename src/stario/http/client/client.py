"""`Client`: policy (base URL, headers, deadlines, redirects, cookies, limits).

Connections are the transport's business; the client builds requests, runs
them through its middleware to the transport, follows redirects, keeps the
cookie jar and reads bodies under `max_response_bytes`.
"""

from __future__ import annotations

import re
import sys
import unicodedata
from asyncio import get_running_loop
from collections.abc import AsyncGenerator, AsyncIterable, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import timedelta
from types import TracebackType
from typing import Any, Self
from urllib.parse import quote, unquote, urlencode, urljoin, urlsplit, urlunsplit

from stario import __version__
from stario.http.client.cookies import (
    CookieJar,
    CookieStore,
    apply_set_cookie,
    serialize_cookie_header,
)
from stario.http.client.encode import encode_request_body, expand_pairs
from stario.http.client.errors import ClientError
from stario.http.client.models import Request, Response, origin_of
from stario.http.client.transport import ClientMiddleware, Send, Transport
from stario.http.client.types import (
    CookieMap,
    FileData,
    FormData,
    HeaderMap,
    QueryParamInput,
)
from stario.http.headers import Headers
from stario.http.sharing import bootstrap_loops
from stario_cython.client import (
    FREE_THREADED,
    Shared,
    freeze,
    freeze_code,
    freeze_owned,
    new_shared,
)
from stario_cython.client import plain_url as _plain_url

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
_CREDENTIAL_HEADERS = ("authorization", "cookie", "proxy-authorization")
# Path characters kept as they are; anything else is percent-encoded.
_PATH_SAFE = "/%!$&'()*+,;=:@~"
# Query characters kept as they are: every visible ASCII character, so the
# caller's query goes out byte for byte (only spaces and non-ASCII change).
_QUERY_SAFE = freeze("".join(chr(c) for c in range(0x21, 0x7F)))
# Characters IDNA2003 (the standard library) and IDNA2008 (browsers) map
# differently: `faß.de` would reach `fass.de` here and `xn--fa-hia.de` there.
_IDNA_AMBIGUOUS = freeze(frozenset("\u00df\u03c2\u200c\u200d"))
# A host as it goes on the wire, with an optional port: a DNS name or IPv4
# address, or an IPv6 address in brackets (urlsplit has checked its form).
_WIRE_HOST = re.compile(
    r"(?:[A-Za-z0-9._-]+|\[[0-9A-Fa-f:.]+(?:%[A-Za-z0-9._~-]+)?\])(?::[0-9]*)?"
)
USER_AGENT = freeze(f"stario/{__version__}")
# Default-ignorable code points (Unicode DerivedCoreProperties) besides the
# format characters (category Cf): IDNA drops them, so `ho\u200bst` would
# reach `host`.
_IGNORABLE = (
    (0x00AD, 0x00AD), (0x034F, 0x034F), (0x061C, 0x061C), (0x115F, 0x1160),
    (0x17B4, 0x17B5), (0x180B, 0x180F), (0x200B, 0x200F), (0x202A, 0x202E),
    (0x2060, 0x206F), (0x3164, 0x3164), (0xFE00, 0xFE0F), (0xFEFF, 0xFEFF),
    (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8), (0x1BCA0, 0x1BCA3), (0x1D173, 0x1D17A),
    (0xE0000, 0xE0FFF),
)  # fmt: skip


# A scheme and the slashes after it, or only slashes, or nothing.
_LEAD = re.compile(r"(?:[A-Za-z][A-Za-z0-9+.-]*:)?[/\\]*")


def _invisible(ch: str) -> bool:
    if unicodedata.category(ch) == "Cf":
        return True
    code = ord(ch)
    return any(lo <= code <= hi for lo, hi in _IGNORABLE)


def shown_url(url: str) -> str:
    """`url` for an error message: no query, no fragment, no credentials.

    Messages reach logs and spans, and all three may carry a key.
    """
    # Whatever the form (`https://`, `https:/`, `https:`, `//`, none).
    lead = _LEAD.match(url)
    assert lead is not None
    start = lead.end()
    rest = url[start:]
    cut = len(rest)
    for mark in "/\\?#":
        found = rest.find(mark)
        if found != -1:
            cut = min(cut, found)
    authority, tail = rest[:cut], rest[cut:].partition("?")[0].partition("#")[0]
    if "@" in authority:
        authority = "***@" + authority.rpartition("@")[2]
    elif "@" in rest:
        # A password with an unencoded `/`, `?` or `#` ends the authority
        # early (`bob:hun#ter2@h`); a port that is not a number gives it away.
        port = authority.rpartition(":")[2] if ":" in authority else ""
        if port and not port.isdigit() and not authority.endswith("]"):
            return f"{lead.group()}***"
    return f"{lead.group()}{authority}{tail}"


def _refuse_controls(url: str) -> None:
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        raise ValueError(
            f"The URL {shown_url(url)!r} holds a control character; percent-encode it."
        )


def _with_params(query: str, params: Sequence[QueryParamInput | None]) -> str:
    pairs: list[tuple[str, str]] = []
    for extra in params:
        if extra is not None:
            pairs.extend(expand_pairs(extra))
    if not pairs:
        return query
    added = urlencode(pairs, doseq=True)
    return f"{query}&{added}" if query else added


def _has_scheme(url: str) -> bool:
    """`url` starts with a URL scheme and a colon (RFC 3986: a letter, then
    letters, digits, `+`, `-` or `.`)."""
    head, colon, _ = url.partition(":")
    if not colon or not head.isascii() or not head[:1].isalpha():
        return False
    rest = head.replace("+", "").replace("-", "").replace(".", "")
    return rest.isalnum() or rest == ""


def absolute_url(url: str, params: Sequence[QueryParamInput | None] = ()) -> str:
    """Check and encode an absolute http(s) URL as it goes on the wire.

    The path is percent-encoded (existing `%XX` escapes kept), the query is
    kept as written (spaces and non-ASCII percent-encoded), a non-ASCII host
    is IDNA-encoded, and `params` are appended to the query.
    """
    plain = _plain_url(url)
    if plain is not None:
        # The common case, read in C: urllib would give the same result.
        if not params:
            return plain
        added = _with_params("", params)
        if not added:
            return plain
        return f"{plain}&{added}" if "?" in plain else f"{plain}?{added}"
    return urllib_absolute_url(url, params)


def urllib_absolute_url(url: str, params: Sequence[QueryParamInput | None] = ()) -> str:
    """`absolute_url` by `urllib.parse` alone: every URL that is not plain."""
    _refuse_controls(url)
    if "\\" in url:
        raise ValueError(
            f"The URL {shown_url(url)!r} holds a backslash; percent-encode it."
        )
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(
            f"{shown_url(url)!r} is not an absolute http:// or https:// URL with a host "
            "(or set base_url on the client and pass a path)."
        )
    if "@" in parts.netloc:
        raise ValueError(
            f"The URL {shown_url(url)!r} carries credentials; send them in a header "
            "(Client(headers=...), or the `bearer` middleware)."
        )
    try:
        port = parts.port
    except ValueError:
        raise ValueError(f"The URL {shown_url(url)!r} has an invalid port.") from None
    if port == 0:
        raise ValueError(
            f"The URL {shown_url(url)!r} names port 0; no server listens there."
        )
    netloc = parts.netloc
    if not netloc.isascii():
        hostname = parts.hostname
        if _IDNA_AMBIGUOUS & set(hostname):
            raise ValueError(
                f"The host {hostname!r} holds a character that the two IDNA "
                "standards map differently; pass its xn-- form instead."
            )
        if any(_invisible(ch) for ch in hostname):
            raise ValueError(
                f"The host {hostname!r} holds an invisible character (a format "
                "or default-ignorable code point) that IDNA would drop; pass "
                "its xn-- form instead."
            )
        host = hostname.encode("idna").decode("ascii")
        netloc = host if port is None else f"{host}:{port}"
    if not _WIRE_HOST.fullmatch(netloc):
        raise ValueError(
            # Without the query: it may carry a key.
            f"Invalid host in {shown_url(url)!r}: use a DNS name, an IP "
            "address, or the xn-- form of an international name."
        )
    path = quote(parts.path or "/", safe=_PATH_SAFE)
    query = _with_params(quote(parts.query, safe=_QUERY_SAFE), params)
    return urlunsplit((parts.scheme, netloc, path, query, ""))


def build_url(
    base_url: str,
    url: str,
    params: Sequence[QueryParamInput | None] = (),
) -> str:
    """The wire URL for `url`: a path under `base_url`, or absolute without one.

    With a `base_url`, `url` is a path (and query) joined to the base path as
    text: the result always has the base's scheme, host and port. A scheme,
    a leading `//`, a backslash, or a `.` / `..` segment (also as `%2e`,
    behind an encoded slash, or with `;` parameters) is refused, so no path can move a request, with the client's default
    headers, to another host.
    """
    if not base_url:
        return absolute_url(url, params)
    return join_url(base_url, url_prefix(base_url), url, params)


def url_prefix(base_url: str) -> str:
    """`scheme://netloc/path` of a base URL, without a trailing slash."""
    base = urlsplit(base_url)
    return f"{base.scheme}://{base.netloc}{base.path.rstrip('/')}"


def join_url(
    base_url: str,
    prefix: str,
    url: str,
    params: Sequence[QueryParamInput | None] = (),
) -> str:
    """`build_url` with the base URL's `url_prefix` made once (a client keeps it)."""
    _refuse_controls(url)
    url = url.partition("#")[0]
    path, sep, query = url.partition("?")
    relative = path[1:] if path.startswith("/") else path
    if (
        _has_scheme(url)
        or "\\" in url
        or relative.startswith("/")
        or any(_dot_segment(segment) for segment in relative.split("/"))
    ):
        raise ValueError(
            f"{shown_url(url)!r} is not a path under base_url "
            f"{shown_url(base_url)!r}. For another "
            "host, use client.derive(base_url=...) or another client."
        )
    joined = f"{prefix}/{relative}" + (f"?{query}" if sep else "")
    return absolute_url(joined, params)


def _dot_segment(segment: str) -> bool:
    """A path segment some server would read as `.` or `..`.

    Also inside the segment once it is decoded (`a%2f..%2fb`: a server that
    decodes `%2F` before it routes), with path parameters (`..;x`, which
    Tomcat and others read as `..`), encoded twice, or with a blank or NUL
    around it (`..%00`, `..%20`).
    """
    # Decoded twice (`%252e`: a proxy in front may decode once already),
    # and without the blanks and NULs some servers strip.
    decoded = unquote(unquote(segment)).replace("\\", "/")
    return any(
        part.partition(";")[0].strip(" \t\r\n\f\v\x00") in (".", "..")
        for part in decoded.split("/")
    )


def merge_headers(target: Headers, incoming: HeaderMap | None) -> None:
    """Merge fields into `target`; later values replace earlier ones for the same name."""
    if incoming is None:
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


def _keep[T](value: T) -> T:
    return value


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
      included); `None` means none.
    - `idle_timeout`: the longest gap between bytes (default: no limit).
    - `follow_redirects`: off by default; `True`, or a function
      `(next_request, history) -> bool`. `max_redirects` caps the chain.
    - `cookies`: `True` for a jar in memory, or a `CookieJar`; none by default.
      (Any object with `cookies_for` and `store`, as `CookieJar` has, works.)
    - `max_response_bytes`: the largest whole body, counted decoded;
      `None` means no limit. Streams are not limited.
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

    def __init__(
        self,
        *,
        base_url: str = "",
        headers: HeaderMap | None = None,
        params: QueryParamInput | None = None,
        timeout: float | None = DEFAULT_TIMEOUT,
        idle_timeout: float | None = None,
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
        merge_headers(default_headers, headers)
        # Kept as pairs: a Headers object is not shared between requests.
        self._headers: tuple[tuple[bytes, bytes], ...] = keep(
            tuple(default_headers.unsafe_items())
        )
        # An immutable copy: the caller's dict may change later, or on another
        # thread while a request reads it.
        self.params: tuple[tuple[str, str], ...] | None = (
            keep(tuple(expand_pairs(params))) if params is not None else None
        )
        self.timeout = keep(timeout)
        self.idle_timeout = keep(idle_timeout)
        self.follow_redirects = follow_redirects
        self.max_redirects = keep(max_redirects)
        self.cookies: CookieStore | None = (
            (new_shared(CookieJar) if self._shared else CookieJar())
            if cookies is True
            else (None if cookies is None or cookies is False else cookies)
        )
        self.max_response_bytes = keep(max_response_bytes)
        self.middleware: tuple[ClientMiddleware, ...] = keep(tuple(middleware))
        self._owns_transport = transport is None
        self.transport: Send = (
            transport if transport is not None else Transport(shared=self._shared)
        )
        # The in-memory pair never leaves the process: a secure channel. Its
        # module is not imported here (it loads the server), and a transport
        # cannot be an `AppTransport` while that module was never loaded.
        app_module = sys.modules.get("stario.http.client.app")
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

    def derive(self, **changes: Any) -> Client:
        """A client with other policy on the same transport (one set of connections).

        `shared` is decided again for the new client (by default: only in
        the bootstrap of a server with several worker loops), so a client
        derived per request is never made immortal.
        """
        settings: dict[str, Any] = {
            "base_url": self.base_url,
            "headers": Headers({k: v for k, v in self._headers}),
            "params": self.params,
            "timeout": self.timeout,
            "idle_timeout": self.idle_timeout,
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
        if self._owns_transport and isinstance(self.transport, Transport):
            await self.transport.aclose()

    def __repr__(self) -> str:
        where = self.base_url or "(no base_url)"
        transport = self.transport
        if isinstance(transport, Transport):
            loops, n_open, n_idle = transport.stats()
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
        idle_timeout: float | None = UNSET,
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
        merge_headers(request_headers, headers)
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
            timeout=self.timeout if timeout is UNSET else timeout,
            idle_timeout=self.idle_timeout if idle_timeout is UNSET else idle_timeout,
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

    # A caller's own `cookie` header is sent, with the jar's and the call's
    # cookies after it (as Go does). TestClient keeps 5.x: it is replaced.
    _keep_caller_cookie = True

    async def _hop(
        self, request: Request, cookies: dict[str, str], caller_cookie: str | None
    ) -> Response:
        """One request on the wire: cookie header in, `Set-Cookie` stored."""
        if self.cookies is None and not cookies:
            if caller_cookie:
                request.headers.set("cookie", caller_cookie)
            return await self.send(request)
        parts = urlsplit(request.url)
        host = parts.hostname or ""
        secure = self._secure(request.url)
        merged: dict[str, str] = {}
        if self.cookies is not None:
            merged.update(self.cookies.cookies_for(host, parts.path or "/", secure))
        merged.update(cookies)
        value = serialize_cookie_header(merged) if merged else ""
        if caller_cookie and (self._keep_caller_cookie or not value):
            value = f"{caller_cookie}; {value}" if value else caller_cookie
        if value:
            request.headers.set("cookie", value)
        response = await self.send(request)
        if self.cookies is not None:
            self.cookies.store(
                host, parts.path or "/", secure, response.headers.getlist("set-cookie")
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
        self, request: Request, response: Response, call_headers: Headers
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
        if (status == 303 and method != "HEAD") or (
            status in (301, 302) and method == "POST"
        ):
            method, content = "GET", None
        elif content is not None and not isinstance(content, bytes):
            return None  # a streamed body cannot be sent again
        headers = Headers()
        if self._leaves_origin(request.url, target):
            first = request.first_url or request.url
            if origin_of(target) == origin_of(first):
                # Back at the origin the call started at: the client's
                # default headers and the call's own go again, as on the
                # first request (and as `bearer` adds its token again).
                for name, value in self._headers:
                    headers.unsafe_add(name, value)
                for name, _ in call_headers.unsafe_items():
                    # The call's value replaces a default.
                    headers.remove(name.decode("latin-1"))
                for name, value in call_headers.unsafe_items():
                    headers.unsafe_add(name, value)
                headers.remove("cookie")  # the call's cookies stayed behind
            else:
                for name, value in call_headers.unsafe_items():
                    headers.unsafe_add(name, value)
                for name in _CREDENTIAL_HEADERS:
                    headers.remove(name)
            content_type = request.headers.get("content-type")
            if content is not None and content_type is not None:
                headers.setdefault("content-type", content_type)
            headers.setdefault("user-agent", USER_AGENT)
        else:
            for name, value in request.headers.unsafe_items():
                headers.unsafe_add(name, value)
            headers.remove("cookie")  # set again for the new URL
        if content is None:
            headers.remove("content-type")
        return Request(
            method,
            target,
            headers=headers,
            content=content,
            timeout=request.timeout,
            idle_timeout=request.idle_timeout,
            deadline=request.deadline,
            span=request.span,
            first_url=request.first_url or request.url,
        )

    async def _follow(
        self,
        request: Request,
        follow: RedirectRule,
        cookies: CookieMap | None,
        call_headers: Headers,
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
        caller_cookie = call_headers.get("cookie")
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
                if len(history) >= self.max_redirects:
                    raise ClientError(
                        f"Too many redirects. Exceeded configured limit of {self.max_redirects}.",
                        # Without the query: it may carry a key.
                        context={"url": hop.url.partition("?")[0]},
                        help_text="Raise max_redirects, or pass follow_redirects=False to see the redirect.",
                    )
                await self._read_whole(response)
                response.elapsed = timedelta(seconds=loop.time() - started)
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
            status = response.status_code if response is not None else "no headers"
            raise TimeoutError(
                f"No complete response within {request.timeout}s ({status} so far)."
            ) from None
        except BaseException:
            if response is not None:
                await response._abort()
            raise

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
        span: Any = None,
    ) -> Response:
        """Send a request and return the response with its body read."""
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
        idle_timeout: float | None = UNSET,
        span: Any = None,
    ) -> AbstractAsyncContextManager[Response]:
        """Yield the response at its headers; read the body inside the block.

        Leaving the block (or cancelling the task) ends the exchange; on
        HTTP/1.1 the connection closes. `timeout` covers the whole block's
        reading, `idle_timeout` each gap between bytes.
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
                idle_timeout=idle_timeout,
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
        idle_timeout: float | None = UNSET,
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
            idle_timeout=idle_timeout,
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
            if step is not None:
                step.exception(exc)
                step.end()
            raise
        await response.aclose()
        if step is not None:
            step.end()

    # --- Shortcuts: same keyword arguments as `request` ---

    async def get(self, url: str, **kwargs: Any) -> Response:
        return await self.request("GET", url, **kwargs)

    async def query(self, url: str, **kwargs: Any) -> Response:
        return await self.request("QUERY", url, **kwargs)

    async def head(self, url: str, **kwargs: Any) -> Response:
        return await self.request("HEAD", url, **kwargs)

    async def post(self, url: str, **kwargs: Any) -> Response:
        return await self.request("POST", url, **kwargs)

    async def put(self, url: str, **kwargs: Any) -> Response:
        return await self.request("PUT", url, **kwargs)

    async def patch(self, url: str, **kwargs: Any) -> Response:
        return await self.request("PATCH", url, **kwargs)

    async def delete(self, url: str, **kwargs: Any) -> Response:
        return await self.request("DELETE", url, **kwargs)

    async def options(self, url: str, **kwargs: Any) -> Response:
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

    The function and its closure cells become immortal. What a cell holds
    only when it is the layer below (`inner`) or a small immutable value:
    a middleware may keep state in a `nonlocal` and rebind it later (a cache
    it resets), and that state must stay free to go. Only objects this
    thread made every reference to change (the owned rule).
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


# What `derive()` takes.
_DERIVE = frozenset(
    {
        "base_url", "headers", "params", "timeout", "idle_timeout",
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


def _headers_of(headers: HeaderMap | None) -> Headers:
    """The headers the caller passed on one call, as `Headers`."""
    out = Headers()
    merge_headers(out, headers)
    return out


freeze_code(globals())
