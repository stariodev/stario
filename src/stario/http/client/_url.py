"""URL helpers: wire form, joining under a base URL, and URLs for messages."""

import re
import unicodedata
from collections.abc import Sequence
from urllib.parse import quote, unquote, urlencode, urlsplit, urlunsplit

from stario.http.client._encode import QueryParamInput, expand_pairs
from stario_cython.client import plain_url as _plain_url
from stario_cython.exchange import freeze, freeze_code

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
    if "." not in segment and "%" not in segment:
        return False
    # Decoded twice (`%252e`: a proxy in front may decode once already),
    # and without the blanks and NULs some servers strip.
    decoded = unquote(unquote(segment)).replace("\\", "/")
    return any(
        part.partition(";")[0].strip(" \t\r\n\f\v\x00") in (".", "..")
        for part in decoded.split("/")
    )


freeze_code(globals())
