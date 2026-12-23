"""Proxy settings: an explicit URL, or `HTTPS_PROXY`, `HTTP_PROXY` and `NO_PROXY`.

The rules are Go's (`httpproxy.FromEnvironment`):

- The lowercase name wins over the uppercase one.
- `HTTP_PROXY` (uppercase) is ignored when `REQUEST_METHOD` is set: under
  CGI a request's `Proxy:` header arrives as that variable ("httpoxy").
- From the environment, `localhost` and loopback addresses never use a
  proxy. An explicit `proxy=` applies to every request.
- `NO_PROXY` is a comma-separated list: `*` (no proxy at all), a host name
  (it and its subdomains), `.example.com` or `*.example.com` (subdomains
  only), an IP address or a CIDR range, each with an optional `:port`.

Only HTTP proxies: `http://` targets go through them in absolute form,
`https://` targets through a `CONNECT` tunnel. Credentials in the proxy URL
go to the proxy only, as `Proxy-Authorization`.
"""

from __future__ import annotations

import base64
from collections.abc import Mapping
from typing import TYPE_CHECKING
from urllib.parse import quote, unquote, urlsplit

if TYPE_CHECKING:
    import ipaddress

    type _Network = ipaddress.IPv4Network | ipaddress.IPv6Network
    type _Address = ipaddress.IPv4Address | ipaddress.IPv6Address


class Proxy:
    """One HTTP proxy: where to connect, and the `Proxy-Authorization` to send."""

    __slots__ = ("authorization", "host", "port", "url")

    def __init__(self, url: str) -> None:
        shown = _redact(url)  # errors never carry the credentials
        raw = url.strip()
        if "://" not in raw:
            raw = f"http://{raw}"  # `host:port`, as curl and Go accept it
        given = urlsplit(raw)
        if "@" in given.path + given.query + given.fragment:
            # A password with an unencoded `/`, `?` or `#`, or an `@` in a
            # path: the two read the same, so neither is guessed at.
            raise ValueError(
                f"The proxy {shown!r} has an `@` after its host part. "
                "Percent-encode `/`, `?`, `#` and `@` in the user and password."
            )
        if given.path not in ("", "/") or given.query or given.fragment:
            raise ValueError(
                f"The proxy {shown!r} has a path, query or fragment; "
                "write it as http://[user:password@]host[:port]."
            )
        scheme, _, rest = raw.partition("://")
        if "@" in rest:
            # The user and password are everything before the last `@`: a
            # password with a `/`, `?` or `#` that was not encoded must not
            # move the host (urlsplit would end the authority there).
            userinfo, _, rest = rest.rpartition("@")
            raw = f"{scheme}://{quote(userinfo, safe=':%')}@{rest}"
        parts = urlsplit(raw)
        if parts.scheme != "http":
            raise ValueError(
                f"The proxy {shown!r} is not an http:// proxy. Only HTTP proxies are "
                "supported (https targets go through them with CONNECT); no SOCKS "
                "and no TLS to the proxy."
            )
        try:
            port = parts.port
        except ValueError:
            raise ValueError(f"The proxy {shown!r} has an invalid port.") from None
        if port == 0:
            raise ValueError(
                f"The proxy {shown!r} names port 0; no proxy listens there."
            )
        if port is None:
            port = 80
        if not parts.hostname:
            raise ValueError(f"The proxy {shown!r} has no host.")
        self.host = parts.hostname
        self.port = port
        self.authorization: bytes | None = None
        if parts.username is not None:
            user = unquote(parts.username)
            password = unquote(parts.password or "")
            token = base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
            self.authorization = f"Basic {token}".encode("ascii")
        # Kept without credentials, for messages and repr.
        shown_host = f"[{self.host}]" if ":" in self.host else self.host
        self.url = f"http://{shown_host}:{port}"

    def __repr__(self) -> str:
        return (
            f"<Proxy {self.url}{' (with credentials)' if self.authorization else ''}>"
        )


def _redact(url: str) -> str:
    # Up to the last `@`: a password may hold a `/` that was not encoded.
    scheme, sep, rest = url.strip().partition("://")
    if not sep:
        scheme, rest = "", url.strip()
    if "@" in rest:
        rest = "***@" + rest.rpartition("@")[2]
    return f"{scheme}{sep}{rest}"


def _env(environ: Mapping[str, str], name: str) -> str:
    if name == "HTTP_PROXY" and "REQUEST_METHOD" in environ:
        # httpoxy: under CGI a `Proxy:` request header becomes HTTP_PROXY,
        # and on Windows the lowercase name reads the same variable. As Go
        # and urllib: no HTTP proxy from the environment there, in any case.
        return ""
    # An empty variable counts as unset, so the lowercase name wins only
    # when it holds a value.
    value = (environ.get(name.lower()) or "").strip()
    if value:
        return value
    return (environ.get(name) or "").strip()


class _Bypass:
    """A parsed `NO_PROXY`."""

    __slots__ = ("all", "domains", "networks")

    def __init__(self, value: str) -> None:
        self.all = False
        # (address network, port or 0)
        self.networks: list[tuple[_Network, int]] = []
        # (name, subdomains only, port or 0)
        self.domains: list[tuple[str, bool, int]] = []
        for raw in value.split(","):
            entry = raw.strip().lower()
            if not entry:
                continue
            if entry == "*":
                self.all = True
                continue
            import ipaddress

            try:
                self.networks.append((ipaddress.ip_network(entry, strict=False), 0))
                continue
            except ValueError:
                pass
            host, port = _split_port(entry)
            try:
                self.networks.append((ipaddress.ip_network(host, strict=False), port))
                continue
            except ValueError:
                pass
            only_subdomains = False
            if host.startswith("*."):
                host, only_subdomains = host[1:], True
            if host.startswith("."):
                host, only_subdomains = host[1:], True
            host = host.rstrip(".")
            if host:
                self.domains.append((host, only_subdomains, port))

    def matches(self, host: str, port: int) -> bool:
        if self.all:
            return True
        host = host.lower().rstrip(".")
        address = _address(host)
        if address is not None:
            return any(
                address in network and (not p or p == port)
                for network, p in self.networks
            )
        for name, only_subdomains, p in self.domains:
            if p and p != port:
                continue
            if host.endswith("." + name) or (not only_subdomains and host == name):
                return True
        return False


def _split_port(entry: str) -> tuple[str, int]:
    if entry.startswith("["):  # [v6]:port
        host, _, rest = entry[1:].partition("]")
        port = rest[1:] if rest.startswith(":") else ""
        return host, int(port) if port.isdigit() else 0
    host, sep, port = entry.rpartition(":")
    if sep and port.isdigit() and ":" not in host:
        return host, int(port)
    return entry, 0


def _address(host: str) -> _Address | None:
    import ipaddress

    try:
        return ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return None


def _loopback(host: str) -> bool:
    if host.lower().rstrip(".") == "localhost":
        return True
    address = _address(host)
    return address is not None and address.is_loopback


class ProxyRules:
    """Which proxy, if any, a request to an origin goes through. Frozen when built.

    A bad proxy URL is kept as its error and raised for the requests that
    would use it, so a stray environment variable cannot break a program
    that never calls out.
    """

    __slots__ = ("_bypass", "_explicit", "_http", "_https")

    def __init__(
        self, proxy: str | None, trust_env: bool, environ: Mapping[str, str]
    ) -> None:
        self._explicit = proxy is not None
        self._bypass: _Bypass | None = None
        if proxy is not None:
            # An explicit proxy is checked at once: the caller wrote it.
            self._http: Proxy | ValueError | None = Proxy(proxy)
            self._https: Proxy | ValueError | None = self._http
            return
        self._http = self._https = None
        if not trust_env:
            return
        self._http = _parse(_env(environ, "HTTP_PROXY"))
        self._https = _parse(_env(environ, "HTTPS_PROXY"))
        if self._http is not None or self._https is not None:
            self._bypass = _Bypass(_env(environ, "NO_PROXY"))

    def for_origin(self, scheme: str, host: str, port: int) -> Proxy | None:
        """The proxy for this origin, or None to connect directly.

        Kept as they are on purpose: `localhost` and loopback addresses skip
        a proxy from the environment (as Go does), and a numeric IP host is
        matched only by IP and CIDR entries of `NO_PROXY`, never by names
        (it then goes through the proxy: the safe side).
        """
        chosen = self._https if scheme == "https" else self._http
        if chosen is None:
            return None
        if not self._explicit:
            if _loopback(host):
                return None
            if self._bypass is not None and self._bypass.matches(host, port):
                return None
        if isinstance(chosen, ValueError):
            raise chosen
        return chosen

    def __repr__(self) -> str:
        return f"<ProxyRules http={self._http!r} https={self._https!r}>"


def _parse(value: str) -> Proxy | ValueError | None:
    if not value:
        return None
    try:
        return Proxy(value)
    except ValueError as exc:
        return exc
