"""The client's cookie jar, and the `Cookie` / `Set-Cookie` wire helpers.

The jar follows RFC 6265: a cookie belongs to the host that set it, or to a
parent domain that host is inside; `Path`, `Secure`, `Max-Age` and `Expires`
are honoured. Without a public-suffix check (`CookieJar(public_suffix=...)`) a
`Domain` with a single label (`com`) is refused unless it is the host itself.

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

import heapq
import re
import socket
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Protocol

from stario._cookie_wire import (
    LEGAL_CHARS,
    RESERVED,
    CookieError,
    cookie_pair,
)
from stario.exceptions import StarioError

# RFC 6265 section 6.1: at least 4096 bytes per cookie, 50 cookies per
# domain and 3000 in all. Past these the jar drops the oldest (browsers
# keep 180 per domain).
MAX_COOKIE_BYTES = 4096
MAX_PER_DOMAIN = 180
MAX_COOKIES = 3000
# RFC 6265bis section 5.6: an attribute with a longer value is ignored.
MAX_ATTRIBUTE_BYTES = 1024

# A cookie name this client stores and sends: a token (RFC 6265 section
# 4.1.1), as `http.cookies` accepts one.
_NAME = frozenset(LEGAL_CHARS)
# Control characters other than HTAB (RFC 6265bis section 5.6): a cookie
# whose value holds one is ignored; it could never go back on a request.
_CONTROL = re.compile("[\x00-\x08\x0a-\x1f\x7f]")


class WireValue(str):
    """A cookie value as a server sent it: it goes back byte for byte."""

    __slots__ = ()


def serialize_cookie_header(
    cookies: Mapping[str, str] | Sequence[tuple[str, str]],
) -> str:
    """Serialize name→value pairs into a `Cookie` header value."""
    if isinstance(cookies, Mapping):
        return "; ".join(_pair(name, value) for name, value in cookies.items())
    return "; ".join(_pair(name, value) for name, value in cookies)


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
    if not eq or not name or not _NAME.issuperset(name) or name.lower() in RESERVED:
        return None
    if _CONTROL.search(value):  # RFC 6265bis 5.6: a control byte voids the line
        return None
    attributes: dict[str, str] = {}
    if rest:
        for part in rest.split(";"):
            key, _, attr = part.partition("=")
            attr = attr.strip(" \t")
            if len(attr) > MAX_ATTRIBUTE_BYTES:
                continue
            attributes[key.strip(" \t").lower()] = attr
    return name, value.strip(" \t"), attributes


def _pair(name: str, value: str) -> str:
    if type(value) is WireValue:
        return f"{name}={value}"
    try:
        return cookie_pair(name, value)
    except CookieError as exc:
        raise StarioError(
            "Invalid cookie name or value",
            context={"name": name},
            help_text="Cookie names and values must follow RFC 6265 rules.",
        ) from exc


def _unquote(value: str) -> str:
    if len(value) < 2 or value[0] != '"' or value[-1] != '"':
        return value
    from http.cookies import _unquote as stdlib_unquote  # type: ignore[attr-defined]

    return stdlib_unquote(value)


def set_cookie_values(lines: Iterable[str]) -> dict[str, str]:
    """Name → value of the cookies `Set-Cookie` lines set, as the jar reads them.

    One cookie per line (`parse_set_cookie`); a value is shown as
    `http.cookies` unquotes it, and empty values are left out.
    """
    cookies: dict[str, str] = {}
    for line in lines:
        parsed = parse_set_cookie(line)
        if parsed is None:
            continue
        value = _unquote(parsed[1])
        if value:
            cookies[parsed[0]] = value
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


def apply_set_cookie(
    cookies: dict[str, str], lines: Iterable[str], host: str, path: str, secure: bool
) -> None:
    """Update a name → value mapping from the `Set-Cookie` lines of a
    response to a request on `host`/`path`.

    For the cookies of one call (`cookies=`) across its redirects. Each
    line goes through the jar's own code (`parse_set_cookie`, `_from_line`):
    the same lines are ignored, with the same limits, and a value goes back
    byte for byte. An expiry in the past removes the name.
    """
    host = _host_name(host)
    now = time.time()
    for line in lines:
        parsed = parse_set_cookie(line)
        if parsed is None:
            continue
        cookie = _from_line(*parsed, host, path, secure, now)
        if cookie is None:
            continue
        if cookie.expires is not None and cookie.expires <= now:
            cookies.pop(cookie.name, None)
        else:
            cookies[cookie.name] = WireValue(cookie.wire)


def _host_name(host: str) -> str:
    """A request host as cookies are scoped: lowercase, without the root dot."""
    host = host.lower()
    return host[:-1] if host.endswith(".") else host


def _is_ip(host: str) -> bool:
    stripped = host.strip("[]")
    if ":" in stripped:
        try:
            socket.inet_pton(socket.AF_INET6, stripped)
            return True
        except OSError:
            return False
    try:
        socket.inet_pton(socket.AF_INET, stripped)
        return True
    except OSError:
        return False


def _domain_match(host: str, domain: str, *, host_is_ip: bool | None = None) -> bool:
    if host == domain:
        return True
    if not host.endswith("." + domain):
        return False
    return not (_is_ip(host) if host_is_ip is None else host_is_ip)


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


type _Key = tuple[str, str, str]


def _key(cookie: _Cookie) -> _Key:
    return (cookie.domain, cookie.path, cookie.name)


class _Edit:
    """A working copy of the jar for one change, used under the jar's lock.

    `live` holds the cookies by (domain, path, name). The queues are heaps
    of `(order, key)`, oldest first, per domain and over the whole jar,
    `Secure` apart from the rest. A replaced cookie keeps the order of the
    one it replaces (RFC 6265 section 5.3, step 11.3), so it keeps its
    place. An entry whose cookie is gone, or was set again with another
    order or another `Secure` flag, is skipped when it reaches the front.
    """

    __slots__ = ("_queues_ready", "count", "live", "queues", "secure")

    def __init__(self, cookies: Iterable[_Cookie], now: float) -> None:
        self.live: dict[_Key, _Cookie] = {}
        self.count: dict[str, int] = {}
        self.secure: dict[str, list[_Cookie]] = {}  # by name
        self.queues: dict[tuple[str | None, bool], list[tuple[int, _Key]]] = {}
        self._queues_ready = False
        for cookie in cookies:
            if cookie.expires is None or cookie.expires > now:  # expired ones go
                self._insert(cookie)

    def _insert(self, cookie: _Cookie) -> None:
        key = _key(cookie)
        self.live[key] = cookie
        self.count[cookie.domain] = self.count.get(cookie.domain, 0) + 1
        if cookie.secure:
            self.secure.setdefault(cookie.name, []).append(cookie)
        if self._queues_ready:
            entry = (cookie.order, key)
            for scope in (cookie.domain, None):
                queue = self.queues.setdefault((scope, cookie.secure), [])
                heapq.heappush(queue, entry)

    def _ensure_queues(self) -> None:
        if self._queues_ready:
            return
        self._queues_ready = True
        for key, cookie in self.live.items():
            entry = (cookie.order, key)
            for scope in (cookie.domain, None):
                self.queues.setdefault((scope, cookie.secure), []).append(entry)
        for queue in self.queues.values():
            heapq.heapify(queue)

    def _is_live(self, cookie: _Cookie) -> bool:
        return self.live.get(_key(cookie)) is cookie

    def remove(self, cookie: _Cookie) -> _Cookie | None:
        """Drop the live cookie with the key of `cookie`, and return it."""
        old = self.live.pop(_key(cookie), None)
        if old is not None:
            self.count[old.domain] -= 1
        return old

    def shadows_secure(self, cookie: _Cookie) -> bool:
        """RFC 6265bis 5.7: an insecure response leaves secure cookies alone.

        It cannot set, overwrite or delete a cookie whose name matches a
        `Secure` one on an overlapping domain and path.
        """
        return any(
            self._is_live(old)
            and (
                _domain_match(old.domain, cookie.domain)
                or _domain_match(cookie.domain, old.domain)
            )
            and _path_match(cookie.path, old.path)
            for old in self.secure.get(cookie.name, ())
        )

    def add(self, cookie: _Cookie, *, insecure: bool) -> None:
        """Add `cookie`; past a limit, evict as RFC 6265bis 5.7 says.

        Expired cookies are already gone. Then the oldest cookie that is not
        `Secure` goes, then (for a secure response only) the oldest `Secure`
        one. When nothing else may go, the new cookie itself is dropped.
        """
        self._insert(cookie)
        while self.count[cookie.domain] > MAX_PER_DOMAIN:
            self._evict(cookie.domain, cookie, insecure)
        while len(self.live) > MAX_COOKIES:
            self._evict(None, cookie, insecure)

    def _oldest(self, scope: str | None, secure: bool) -> _Cookie | None:
        queue = self.queues.get((scope, secure))
        while queue:
            order, key = queue[0]
            cookie = self.live.get(key)
            if cookie is not None and cookie.order == order and cookie.secure == secure:
                return cookie
            heapq.heappop(queue)
        return None

    def _evict(self, scope: str | None, new: _Cookie, insecure: bool) -> None:
        self._ensure_queues()
        victim = self._oldest(scope, False)
        if victim is None and not insecure:
            victim = self._oldest(scope, True)
        self.remove(victim if victim is not None else new)

    def snapshot(self) -> tuple[_Cookie, ...]:
        return tuple(self.live.values())


class CookieJar(Mapping[str, str]):
    """Cookies kept between requests, scoped by domain, path, `Secure` and expiry.

    As a mapping it reads name → value over every live cookie (the most
    recently set wins when two domains or paths share a name). `set`,
    `delete` and `clear` change it.

    `public_suffix`: an optional function `(domain: str) -> bool` that says
    whether a domain is a public suffix (`com`, `co.uk`, `github.io`), as Go's
    `cookiejar.Options.PublicSuffixList` does and RFC 6265 section 5.3 step 5
    asks. A `Set-Cookie` whose `Domain` is a public suffix is ignored, unless
    the `Domain` is the request host itself: then the cookie is host-only and
    reaches no subdomain. The domain is lowercase, without a leading dot.
    With no function, only a single-label `Domain` is refused. Stario ships no
    list (it would cost import memory); build the check from a package that
    does, for example `publicsuffixlist`:

        from publicsuffixlist import PublicSuffixList

        psl = PublicSuffixList()
        jar = CookieJar(public_suffix=lambda d: psl.publicsuffix(d) == d)
        client = Client(cookies=jar)

    `Client(cookies=True)` makes a jar with no function.
    """

    __module__ = "stario.http.client"  # the public path: repr, tracebacks, pickle

    __slots__ = ("_cookies", "_lock", "_order", "_public_suffix")

    def __init__(self, *, public_suffix: Callable[[str], bool] | None = None) -> None:
        if public_suffix is not None and not callable(public_suffix):
            raise TypeError("public_suffix must be a function (domain: str) -> bool.")
        self._public_suffix = public_suffix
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
            _Cookie(name, value, _host_name(domain), True, path, secure, None, 0, wire),
            delete=False,
            insecure=False,
        )

    def delete(self, name: str, *, domain: str | None = None) -> None:
        """Drop cookies named `name` (on `domain` only, when given)."""
        if domain is not None:
            domain = _host_name(domain)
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
        self._apply([(cookie, delete)], insecure=insecure)

    def _apply(
        self, changes: Iterable[tuple[_Cookie, bool]], *, insecure: bool
    ) -> None:
        """Apply `(cookie, delete)` changes as one new snapshot.

        The snapshot is copied once per call, not once per cookie, and the
        copy is indexed, so a response with many `Set-Cookie` lines costs
        time linear in the jar and the lines. `insecure`: the response came
        over a channel that is not secure; it never sets, replaces, removes
        or evicts a `Secure` cookie.
        """
        with self._lock:
            edit = _Edit(self._cookies, time.time())
            for cookie, delete in changes:
                if insecure and edit.shadows_secure(cookie):
                    continue
                old = edit.remove(cookie)
                if delete:
                    continue
                if old is not None:  # a replacement keeps its creation order
                    order = old.order
                else:
                    self._order += 1
                    order = self._order
                edit.add(replace(cookie, order=order), insecure=insecure)
            self._cookies = edit.snapshot()

    # -- the wire -------------------------------------------------------------

    def store(self, host: str, path: str, secure: bool, lines: Iterable[str]) -> None:
        """Apply `Set-Cookie` lines from a response to a request on `host`/`path`.

        `secure` says whether that request went over a secure channel.
        """
        host = _host_name(host)
        now = time.time()
        changes: list[tuple[_Cookie, bool]] = []
        for line in lines:
            parsed = parse_set_cookie(line)
            if parsed is None:
                continue
            cookie = _from_line(*parsed, host, path, secure, now, self._public_suffix)
            if cookie is None:
                continue
            # Only an expiry in the past deletes (Max-Age<=0, an old Expires);
            # `a=` and `a=""` store an empty value (RFC 6265 section 5.3).
            gone = cookie.expires is not None and cookie.expires <= now
            changes.append((cookie, gone))
        if changes:
            self._apply(changes, insecure=not secure)

    def cookies_for(self, host: str, path: str, secure: bool) -> list[tuple[str, str]]:
        """The (name, value) pairs a request to `host`/`path` carries, in RFC order."""
        cookies = self._cookies
        if not cookies:
            return []
        host = _host_name(host)
        host_is_ip: bool | None = None
        now = time.time()
        found: list[_Cookie] = []
        for c in cookies:
            if c.secure and not secure:
                continue
            if c.expires is not None and c.expires <= now:
                continue
            if not _path_match(path, c.path):
                continue
            if c.host_only:
                if host != c.domain:
                    continue
            elif host != c.domain:
                if host_is_ip is None:
                    host_is_ip = _is_ip(host)
                if not _domain_match(host, c.domain, host_is_ip=host_is_ip):
                    continue
            found.append(c)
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
    public_suffix: Callable[[str], bool] | None = None,
) -> _Cookie | None:
    if len(name.encode()) + len(wire.encode()) > MAX_COOKIE_BYTES:
        return None  # RFC 6265bis: a cookie over 4096 bytes is ignored
    secure = "secure" in attributes
    if secure and not secure_channel:
        return None  # RFC 6265bis: a Secure cookie only comes from a secure origin
    lowered = name.lower()
    if lowered.startswith("__secure-") and not secure:
        return None
    raw_domain = attributes.get("domain", "").lower()
    if raw_domain.startswith("."):  # one leading dot is dropped (RFC 6265 5.2.3)
        raw_domain = raw_domain[1:]
        if raw_domain.startswith("."):
            return None
    path = attributes.get("path", "")
    if not path or not path.startswith("/"):
        path = _default_path(request_path)
    if lowered.startswith("__host-") and (not secure or raw_domain or path != "/"):
        return None
    if raw_domain:
        # RFC 6265 section 5.3: any Domain makes a domain cookie, also the
        # host's own name (it then reaches the host's subdomains). An IP
        # address has no subdomains, so its cookie stays host-only.
        if public_suffix is not None and public_suffix(raw_domain):
            # Step 5: a public suffix is the host's own name (host-only), or
            # the cookie is ignored.
            if raw_domain != host:
                return None
            domain, host_only = host, True
        elif raw_domain != host and (
            not _domain_match(host, raw_domain) or "." not in raw_domain
        ):
            return None
        else:
            domain, host_only = raw_domain, _is_ip(raw_domain)
    else:
        domain, host_only = host, True
    # The mapping shows the value as `http.cookies` reads it (quotes and
    # their escapes removed); the wire keeps what the server wrote.
    value = _unquote(wire)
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


# `email.utils` (0.1 MB with what it loads) is needed only for a cookie
# with `Expires`: loaded at the first one, then read from this global (no
# import statement runs again).
_parsedate: Callable[[str], datetime] | None = None


def _load_parsedate() -> Callable[[str], datetime]:
    global _parsedate
    from email.utils import parsedate_to_datetime

    _parsedate = parsedate_to_datetime
    return parsedate_to_datetime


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
            parsed = (_parsedate or _load_parsedate())(expires)
            if parsed.tzinfo is None:  # a date with no zone is UTC, not local time
                parsed = parsed.replace(tzinfo=UTC)
            when = parsed.timestamp()
        except TypeError, ValueError, OverflowError, IndexError:
            return None
        return min(when, now + _MAX_LIFETIME)
    return None
