"""Middleware helpers for handler wrappers."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from typing import Literal
from urllib.parse import quote

from stario.exceptions import StarioError
from stario.http.context import Context, Handler, Middleware
from stario.http.request import Request
from stario.http.writer import Writer
from stario_cython.exchange import encode_header_value, freeze

type ErrorResponder = Callable[[Context, Writer, BaseException], Awaitable[None]]


def catch_errors(
    *exc_types: type[BaseException],
    respond: ErrorResponder,
) -> Middleware:
    """Wrap a handler so listed exceptions become HTTP responses when nothing was sent.

    If the handler already started a response (`w.started`), the exception is
    re-raised so the framework can abort the in-flight body.
    """
    if not exc_types:
        raise StarioError(
            "catch_errors requires at least one exception type",
            help_text="Pass one or more exception classes, e.g. catch_errors(MyError, respond=...).",
        )
    for exc_type in exc_types:
        if not (isinstance(exc_type, type) and issubclass(exc_type, BaseException)):
            raise StarioError(
                "catch_errors exception types must be BaseException subclasses",
                context={"got": repr(exc_type)},
                help_text="Pass exception classes, e.g. catch_errors(MyError, respond=...).",
            )

    def middleware(handler: Handler) -> Handler:
        async def wrapped(c: Context, w: Writer) -> None:
            try:
                await handler(c, w)
            except exc_types as exc:
                if w.started:
                    raise
                await respond(c, w, exc)

        return wrapped

    return middleware


_FETCH_SAFE_METHODS = freeze(frozenset({"GET", "HEAD", "OPTIONS", "TRACE"}))
_FETCH_SITES_OK = freeze(frozenset({"same-origin", "none"}))
_FETCH_SITES_OK_SAME_SITE = freeze(_FETCH_SITES_OK | {"same-site"})


def _strip_default_port(authority: str, scheme: str) -> str:
    default = ":443" if scheme == "https" else ":80" if scheme == "http" else ""
    if default and authority.endswith(default):
        return authority[: -len(default)]
    return authority


def _origin_scheme_and_authority(value: str) -> tuple[str, str]:
    """`(scheme, host[:port])` lowercased with default port stripped; `('', '')` if invalid."""
    scheme, sep, rest = value.strip().lower().partition("://")
    if (
        not sep
        or scheme not in ("http", "https")
        or not rest
        or any(ch in rest for ch in "/@?# \t")
    ):
        return "", ""
    authority = _strip_default_port(rest, scheme)
    return (scheme, authority) if authority else ("", "")


def _host_authority(value: str, scheme: str) -> str:
    """`host[:port]` from a `Host` header, lowercased with `scheme`'s default port stripped."""
    value = value.strip()
    if not value:
        return ""
    authority = value.split("/", 1)[0].rsplit("@", 1)[-1].lower()
    return _strip_default_port(authority, scheme)


def _origin(value: str) -> str:
    """`scheme://host[:port]` lowercased, default port stripped; "" if not one."""
    scheme, authority = _origin_scheme_and_authority(value)
    return f"{scheme}://{authority}" if authority else ""


def _exempt_prefixes(paths: Iterable[str]) -> tuple[tuple[bytes, bytes], ...]:
    # Compared with the raw path: the decoded path of `/hooks%2Fx` starts
    # with `/hooks/`, but the router matches it as one segment elsewhere.
    out: list[tuple[bytes, bytes]] = []
    for path in paths:
        if not path.startswith("/"):
            raise StarioError(
                "same_origin exempt paths must start with '/'",
                context={"path": path},
            )
        p = quote(path.rstrip("/"), safe="/!$&'()*+,;=:@").encode("ascii")
        out.append((p, p + b"/"))
    return tuple(out)


def same_origin(
    *,
    allow_same_site: bool = False,
    trusted_origins: Iterable[str] = (),
    exempt: Iterable[str] = (),
) -> Middleware:
    """CSRF protection: reject cross-origin state-changing requests (403).

    Browsers send `Sec-Fetch-Site` (all major ones since 2023) and `Origin`,
    and a page cannot set either one. So a form or `fetch` on another site
    cannot post here with the user's cookies. This needs no tokens and no
    state. Use it on every app with a cookie login:

    ```python
    app.use(same_origin(exempt=["/hooks"]))
    ```

    For methods other than GET/HEAD/OPTIONS/TRACE:

    - `Sec-Fetch-Site` present: `same-origin` and `none` pass (`same-site`
      too with `allow_same_site=True`).
    - `Sec-Fetch-Site` absent, `Origin` present: the Origin authority must
      equal the `Host` authority; `null` fails.
    - Neither header: pass. The client is not a browser (curl, a webhook from
      a server), so it has no cookies of the user to misuse.
    - `trusted_origins` (`"https://pay.example.com"`): a request whose
      `Origin` is in the list passes, for a cross-site form that may post
      here (a payment return).
    - `exempt` (`"/hooks"`): requests under these path prefixes skip the
      check (`/hooks` covers `/hooks` and `/hooks/...`, not `/hooksx`). The
      prefix matches the path as sent, so `/hooks%2Fx` is not exempt.

    The check does not cover GET: a GET must never change state. The only
    gap is a browser older than about 2023 with neither header; CSRF tokens
    would add only that.
    """
    trusted: set[str] = set()
    for value in trusted_origins:
        origin = _origin(value)
        if not origin:
            raise StarioError(
                "same_origin trusted_origins must be origins like 'https://host[:port]'",
                context={"origin": value},
            )
        trusted.add(origin)
    prefixes = _exempt_prefixes(exempt)
    allowed_sites = _FETCH_SITES_OK_SAME_SITE if allow_same_site else _FETCH_SITES_OK

    def blocked(req: Request) -> bool:
        method = req.method
        if method in _FETCH_SAFE_METHODS or (
            not method.isupper() and method.upper() in _FETCH_SAFE_METHODS
        ):
            return False
        if prefixes:
            raw = req.raw_path
            for p, p_slash in prefixes:
                if raw == p or raw.startswith(p_slash):
                    return False
        fetch_site = req.headers.get("sec-fetch-site")
        if fetch_site is not None:
            if fetch_site in allowed_sites or fetch_site.lower() in allowed_sites:
                return False
            if not trusted:
                return True
            origin = req.headers.get("origin")
            return origin is None or _origin(origin) not in trusted
        origin = req.headers.get("origin")
        if origin is None:
            return False
        if origin.strip() == "null":
            return True
        origin_scheme, origin_auth = _origin_scheme_and_authority(origin)
        host = req.headers.get("host") or ""
        host_auth = _host_authority(host, origin_scheme) if origin_auth else ""
        cross = not origin_auth or not host_auth or origin_auth != host_auth
        if not cross:
            return False
        if not trusted:
            return True
        return f"{origin_scheme}://{origin_auth}" not in trusted

    def middleware(handler: Handler) -> Handler:
        async def wrapped(c: Context, w: Writer) -> None:
            method = getattr(c, "_http_method", None)
            if method in _FETCH_SAFE_METHODS:
                await handler(c, w)
                return
            if blocked(c.req):
                w.text("Cross-origin request blocked", 403)
                return
            await handler(c, w)

        return wrapped

    return middleware


def security_headers(
    *,
    frame: Literal["DENY", "SAMEORIGIN"] | None = "DENY",
    referrer: str | None = "strict-origin-when-cross-origin",
    hsts: int | None = None,
) -> Middleware:
    """Set baseline security response headers before the handler runs.

    Sets `x-content-type-options: nosniff` always; `x-frame-options` to
    `frame` and `referrer-policy` to `referrer` unless `None`;
    `strict-transport-security: max-age=<hsts>; includeSubDomains` when
    `hsts` (seconds) is given — use it only when the whole site is HTTPS.
    Headers are set before `handler` runs, so a handler may override one.
    """
    if frame is not None and frame not in ("DENY", "SAMEORIGIN"):
        raise StarioError(
            "security_headers frame must be 'DENY', 'SAMEORIGIN' or None",
            context={"frame": frame},
        )
    if hsts is not None and (
        isinstance(hsts, bool) or not isinstance(hsts, int) or hsts < 0
    ):
        raise StarioError(
            "security_headers hsts must be an int >= 0 or None",
            context={"hsts": hsts},
        )
    pairs: list[tuple[bytes, bytes]] = [(b"x-content-type-options", b"nosniff")]
    if frame is not None:
        pairs.append((b"x-frame-options", frame.encode("ascii")))
    if referrer is not None:
        pairs.append((b"referrer-policy", encode_header_value(referrer)))
    if hsts is not None:
        pairs.append(
            (
                b"strict-transport-security",
                f"max-age={hsts}; includeSubDomains".encode("ascii"),
            )
        )
    fixed = tuple(pairs)

    def middleware(handler: Handler) -> Handler:
        async def wrapped(c: Context, w: Writer) -> None:
            headers = w.headers
            for name, value in fixed:
                headers.unsafe_set(name, value)
            await handler(c, w)

        return wrapped

    return middleware
