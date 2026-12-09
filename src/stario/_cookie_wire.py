"""The cookie wire format shared by the server and the client.

One definition of which characters a cookie name and value may hold, how a
value is quoted, and which attribute names a cookie may not be called. The
output of `cookie_pair` is byte for byte what `http.cookies.SimpleCookie`
writes for one cookie, without building a SimpleCookie and a Morsel.

Its own module so the client does not import `stario.cookies`, which loads
`hashlib`, `hmac` and the server's request and writer types.
"""

import http.cookies
import re
import string
from collections.abc import Iterable, Iterator

CookieError = http.cookies.CookieError

# `http.cookies._LegalChars`: the characters of a name, and of a value that
# needs no quotes.
LEGAL_CHARS = string.ascii_letters + string.digits + "!#$%&'*+-.^_`|~:"
is_legal = re.compile(f"[{re.escape(LEGAL_CHARS)}]+").fullmatch

# `http.cookies._Translator`: a character outside the legal set, space and
# `()/<=>?@[]{}` becomes a three-digit octal escape; `"` and `\` get a
# backslash.
QUOTE = {
    n: f"\\{n:03o}"
    for n in set(range(256)) - set(map(ord, LEGAL_CHARS + " ()/<=>?@[]{}"))
}
QUOTE.update({ord('"'): '\\"', ord("\\"): "\\\\"})

# `Morsel._reserved`: a cookie may not be named one of these attributes.
RESERVED = frozenset(
    (
        "expires",
        "path",
        "comment",
        "domain",
        "max-age",
        "secure",
        "httponly",
        "version",
        "samesite",
        "partitioned",
    )
)


def cookie_pair(name: str, value: object) -> str:
    """`name=value` as SimpleCookie writes it; `CookieError` where it raises.

    The value is `str(value)`, quoted unless it is all legal characters.
    """
    if name.lower() in RESERVED:
        raise CookieError(f"Attempt to set a reserved key {name!r}")
    if not is_legal(name):
        raise CookieError(f"Illegal key {name!r}")
    text = str(value)
    return f"{name}={text if is_legal(text) else '"' + text.translate(QUOTE) + '"'}"


def morsels_from_lines(
    header_values: Iterable[str],
) -> Iterator[tuple[str, http.cookies.Morsel[str]]]:
    """Yield `(name, morsel)` from header field-values; skip malformed lines."""
    for header_value in header_values:
        if not header_value:
            continue
        parsed = http.cookies.SimpleCookie()
        try:
            parsed.load(header_value)
        except http.cookies.CookieError:
            continue
        yield from parsed.items()
