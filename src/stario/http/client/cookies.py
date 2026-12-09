"""The client's cookie jar, and the `Cookie` / `Set-Cookie` wire helpers.

The jar follows RFC 6265: a cookie belongs to the host that set it, or to a
parent domain that host is inside; `Path`, `Secure`, `Max-Age` and `Expires`
are honoured. There is no public-suffix list, so a `Domain` with a single
label (`com`) is refused unless it is the host itself.

A `Set-Cookie` line is one cookie (`parse_set_cookie`, RFC 6265 section
5.2): the pair before the first `;`, then attributes. The value goes back
to the server byte for byte, as a browser sends it. The jar is bounded: a
cookie over 4096 bytes is ignored, and past `MAX_PER_DOMAIN` cookies for one
domain, or `MAX_COOKIES` in all, the oldest go (RFC 6265 section 6.1).

The jar is shared by every event loop that uses the client. Readers take the
current snapshot (a tuple) without a lock; a change builds a new snapshot and
swaps it in under a `threading.Lock`, held for the swap only. A change that
depends on the snapshot (an insecure response may not replace a `Secure`
cookie) is decided under that lock too, against the snapshot it replaces.
"""

from __future__ import annotations

import http.cookies
import ipaddress
import threading
import time
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import UTC
from email.utils import parsedate_to_datetime
from typing import Protocol

from stario._cookie_lines import morsels_from_lines
from stario.exceptions import StarioError

# RFC 6265 section 6.1: at least 4096 bytes per cookie, 50 cookies per
# domain and 3000 in all. Past these the jar drops the oldest (browsers
# keep 180 per domain).
MAX_COOKIE_BYTES = 4096
MAX_PER_DOMAIN = 180
MAX_COOKIES = 3000

# A cookie name this client stores and sends: a token (RFC 6265 section
# 4.1.1), as `http.cookies` accepts one.
_NAME = frozenset(
    "!#$%&'*+-.^_`|~:0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
)
# Attribute names `http.cookies` reserves: a cookie may not be called so.
_RESERVED = frozenset(http.cookies.Morsel._reserved)  # type: ignore[attr-defined]


class WireValue(str):
    """A cookie value as a server sent it: it goes back byte for byte."""

    __slots__ = ()


def serialize_cookie_header(cookies: Mapping[str, str]) -> str:
    """Serialize name→value pairs into a `Cookie` header value."""
    return "; ".join(_pair(name, value) for name, value in cookies.items())


def parse_set_cookie(line: str) -> tuple[str, str, dict[str, str]] | None:
    """One `Set-Cookie` line as `(name, value, attributes)`; None when ignored.

    RFC 6265 section 5.2: the name and value are what stands before the
    first `;`, around its first `=`; everything after is attributes (names
    lowercased, the last of a name wins), never another cookie. The value
    is kept as written, quotes included. A line with no `=`, with an empty
    name, or with a name that is not a token is ignored.
    """
    pair, _, rest = line.partition(";")
    name, eq, value = pair.partition("=")
    name = name.strip(" \t")
    if not eq or not name or not _NAME.issuperset(name) or name.lower() in _RESERVED:
        return None
    attributes: dict[str, str] = {}
    if rest:
        for part in rest.split(";"):
            key, _, attr = part.partition("=")
            attributes[key.strip(" \t").lower()] = attr.strip(" \t")
    return name, value.strip(" \t"), attributes


def _pair(name: str, value: str) -> str:
    if type(value) is WireValue:
        return f"{name}={value}"
    jar = http.cookies.SimpleCookie()
    try:
        jar[name] = value
    except http.cookies.CookieError as exc:
        raise StarioError(
            "Invalid cookie name or value",
            context={"name": name},
            help_text="Cookie names and values must follow RFC 6265 rules.",
        ) from exc
    return jar[name].OutputString()


def parse_set_cookie_headers(set_cookie_values: Iterable[str]) -> dict[str, str]:
    """Parse `Set-Cookie` header lines into a name→value mapping (non-empty values only)."""
    cookies: dict[str, str] = {}
    for name, morsel in morsels_from_lines(set_cookie_values):
        if morsel.value != "":
            cookies[name] = morsel.value
    return cookies


class CookieStore(Protocol):
    """What the client asks of a jar: the cookies for a request, and storing new ones."""

    def cookies_for(
        self, host: str, path: str, secure: bool
    ) -> list[tuple[str, str]]: ...
    def store(
        self, host: str, path: str, secure: bool, lines: Iterable[str]
    ) -> None: ...


@dataclass(slots=True, frozen=True)
class _Cookie:
    name: str
    value: str
    domain: str
    host_only: bool
    path: str
    secure: bool
    expires: float | None  # wall-clock seconds; None until the client exits
    order: int
    # The value as it goes on the wire: what the server wrote, or the
    # quoted form of a value set through `CookieJar.set`.
    wire: str = ""


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return True


def _domain_match(host: str, domain: str) -> bool:
    return host == domain or (host.endswith("." + domain) and not _is_ip(host))


def _path_match(request_path: str, cookie_path: str) -> bool:
    if request_path == cookie_path:
        return True
    if request_path.startswith(cookie_path):
        return cookie_path.endswith("/") or request_path[len(cookie_path)] == "/"
    return False


def _default_path(request_path: str) -> str:
    if not request_path.startswith("/") or request_path.count("/") == 1:
        return "/"
    return request_path[: request_path.rindex("/")]


class CookieJar(Mapping[str, str]):
    """Cookies kept between requests, scoped by domain, path, `Secure` and expiry.

    As a mapping it reads name → value over every live cookie (the most
    recently set wins when two domains or paths share a name). `set`,
    `delete` and `clear` change it.
    """

    __slots__ = ("_cookies", "_lock", "_order")

    def __init__(self) -> None:
        self._cookies: tuple[_Cookie, ...] = ()
        self._lock = threading.Lock()
        self._order = 0

    # -- changes ------------------------------------------------------------

    def set(
        self,
        name: str,
        value: str,
        *,
        domain: str,
        path: str = "/",
        secure: bool = False,
    ) -> None:
        """Store a cookie for exactly `domain` (a host-only cookie)."""
        wire = _pair(name, value).partition("=")[2]  # validates, and quotes
        self._put(
            _Cookie(name, value, domain.lower(), True, path, secure, None, 0, wire),
            delete=False,
            insecure=False,
        )

    def delete(self, name: str, *, domain: str | None = None) -> None:
        """Drop cookies named `name` (on `domain` only, when given)."""
        if domain is not None:
            domain = domain.lower()
        with self._lock:
            self._cookies = tuple(
                c
                for c in self._cookies
                if not (c.name == name and (domain is None or c.domain == domain))
            )

    def clear(self) -> None:
        with self._lock:
            self._cookies = ()

    def _put(self, cookie: _Cookie, *, delete: bool, insecure: bool) -> None:
        with self._lock:
            if insecure and self._shadows_secure(cookie):
                return
            now = time.time()
            kept = [
                c
                for c in self._cookies
                if not (
                    c.name == cookie.name
                    and c.domain == cookie.domain
                    and c.path == cookie.path
                )
                and (c.expires is None or c.expires > now)  # expired ones go
            ]
            if not delete:
                self._order += 1
                kept.append(replace(cookie, order=self._order))
                # Bounded: past the limits the oldest go (the snapshot is
                # in the order the cookies were set).
                domain = cookie.domain
                extra = sum(c.domain == domain for c in kept) - MAX_PER_DOMAIN
                if extra > 0:
                    trimmed = []
                    for c in kept:
                        if extra > 0 and c.domain == domain:
                            extra -= 1
                        else:
                            trimmed.append(c)
                    kept = trimmed
                if len(kept) > MAX_COOKIES:
                    kept = kept[len(kept) - MAX_COOKIES :]
            self._cookies = tuple(kept)

    # -- the wire -------------------------------------------------------------

    def store(self, host: str, path: str, secure: bool, lines: Iterable[str]) -> None:
        """Apply `Set-Cookie` lines from a response to a request on `host`/`path`.

        `secure` says whether that request went over a secure channel.
        """
        host = host.lower()
        now = time.time()
        for line in lines:
            parsed = parse_set_cookie(line)
            if parsed is None:
                continue
            cookie = _from_line(*parsed, host, path, secure, now)
            if cookie is None:
                continue
            gone = cookie.value == "" or (
                cookie.expires is not None and cookie.expires <= now
            )
            self._put(cookie, delete=gone, insecure=not secure)

    def _shadows_secure(self, cookie: _Cookie) -> bool:
        """RFC 6265bis 5.7: an insecure response leaves secure cookies alone.

        It cannot set, overwrite or delete a cookie whose name matches a
        `Secure` one on an overlapping domain and path. Called under the lock.
        """
        return any(
            old.secure
            and old.name == cookie.name
            and (
                _domain_match(old.domain, cookie.domain)
                or _domain_match(cookie.domain, old.domain)
            )
            and _path_match(cookie.path, old.path)
            for old in self._cookies
        )

    def cookies_for(self, host: str, path: str, secure: bool) -> list[tuple[str, str]]:
        """The (name, value) pairs a request to `host`/`path` carries, in RFC order."""
        host = host.lower()
        now = time.time()
        found = [
            c
            for c in self._cookies
            if (host == c.domain if c.host_only else _domain_match(host, c.domain))
            and _path_match(path, c.path)
            and (secure or not c.secure)
            and (c.expires is None or c.expires > now)
        ]
        found.sort(key=lambda c: (-len(c.path), c.order))
        return [(c.name, WireValue(c.wire)) for c in found]

    # -- Mapping --------------------------------------------------------------

    def _live(self) -> dict[str, str]:
        now = time.time()
        live = sorted(
            (c for c in self._cookies if c.expires is None or c.expires > now),
            key=lambda c: c.order,
        )
        return {c.name: c.value for c in live}

    def __getitem__(self, name: str) -> str:
        return self._live()[name]

    def __iter__(self) -> Iterator[str]:
        return iter(self._live())

    def __len__(self) -> int:
        return len(self._live())

    def __repr__(self) -> str:
        return f"CookieJar({len(self._cookies)} cookies)"


def _from_line(
    name: str,
    wire: str,
    attributes: dict[str, str],
    host: str,
    request_path: str,
    secure_channel: bool,
    now: float,
) -> _Cookie | None:
    if len(name.encode()) + len(wire.encode()) > MAX_COOKIE_BYTES:
        return None  # RFC 6265bis: a cookie over 4096 bytes is ignored
    secure = "secure" in attributes
    if secure and not secure_channel:
        return None  # RFC 6265bis: a Secure cookie only comes from a secure origin
    lowered = name.lower()
    if lowered.startswith("__secure-") and not secure:
        return None
    raw_domain = attributes.get("domain", "").lstrip(".").lower()
    path = attributes.get("path", "")
    if not path or not path.startswith("/"):
        path = _default_path(request_path)
    if lowered.startswith("__host-") and (not secure or raw_domain or path != "/"):
        return None
    if raw_domain and raw_domain != host:
        if not _domain_match(host, raw_domain) or "." not in raw_domain:
            return None
        domain, host_only = raw_domain, False
    else:
        domain, host_only = host, True
    # The mapping shows the value as `http.cookies` reads it (quotes and
    # their escapes removed); the wire keeps what the server wrote.
    value = http.cookies._unquote(wire)  # type: ignore[attr-defined]
    return _Cookie(
        name,
        value,
        domain,
        host_only,
        path,
        secure,
        _expiry(attributes, now),
        0,
        wire,
    )


# RFC 6265bis caps a cookie's lifetime at 400 days.
_MAX_LIFETIME = 400 * 24 * 3600


def _expiry(attributes: Mapping[str, str], now: float) -> float | None:
    """When the cookie expires; a malformed or absurd attribute is ignored."""
    max_age = attributes.get("max-age", "")
    digits = max_age.removeprefix("-")
    if digits.isascii() and digits.isdigit():
        if max_age.startswith("-"):
            return now  # expired
        significant = digits.lstrip("0")
        # Sixteen digits already pass the cap; a longer run is not parsed.
        seconds = _MAX_LIFETIME if len(significant) > 16 else int(digits)
        return now + min(seconds, _MAX_LIFETIME)
    expires = attributes.get("expires", "")
    if expires:
        try:
            parsed = parsedate_to_datetime(expires)
            if parsed.tzinfo is None:  # a date with no zone is UTC, not local time
                parsed = parsed.replace(tzinfo=UTC)
            when = parsed.timestamp()
        except (TypeError, ValueError, OverflowError, IndexError):
            return None
        return min(when, now + _MAX_LIFETIME)
    return None
