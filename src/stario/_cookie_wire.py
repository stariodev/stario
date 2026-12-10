"""The cookie wire format shared by the server and the client.

One definition of which characters a cookie name and value may hold, how a
value is quoted, and which attribute names a cookie may not be called. The
output of `cookie_pair` is byte for byte what `http.cookies.SimpleCookie`
writes for one cookie, without building a SimpleCookie and a Morsel.

Its own module so the client does not import `stario.cookies`, which loads
`hashlib`, `hmac` and the server's request and writer types.
"""

import re
import string
from collections.abc import Iterable, Iterator

# Not `import http.cookies` and then `http.cookies.CookieError`: importlib
# sets the `cookies` attribute of `http` only after it marks the submodule
# loaded, so a thread that imports it in between does not wait and finds
# no attribute (CPython 3.14). A from-import reads `sys.modules`.
from http.cookies import CookieError, Morsel, SimpleCookie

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


# C0 controls and DEL: refused in a name or a value. Python 3.14.6's
# SimpleCookie refuses them too, 3.14.0's does not; this does on every one.
_has_control = re.compile("[\x00-\x1f\x7f]").search


def cookie_pair(name: str, value: object) -> str:
    """`name=value` as SimpleCookie writes it, for a name and value it accepts.

    The value is `str(value)`, quoted unless it is all legal characters.
    `CookieError` for a reserved or illegal name, and for a control
    character (0x00 to 0x1F, 0x7F) in the name or the value, whatever the
    Python version.
    """
    if name.lower() in RESERVED:
        raise CookieError(f"Attempt to set a reserved key {name!r}")
    if not is_legal(name):
        raise CookieError(f"Illegal key {name!r}")
    text = str(value)
    if _has_control(text):
        raise CookieError("Control characters are not allowed in cookies")
    return f"{name}={text if is_legal(text) else '"' + text.translate(QUOTE) + '"'}"


def morsels_from_lines(
    header_values: Iterable[str],
) -> Iterator[tuple[str, Morsel[str]]]:
    """Yield `(name, morsel)` from header field-values; skip malformed lines."""
    for header_value in header_values:
        if not header_value:
            continue
        parsed = SimpleCookie()
        try:
            parsed.load(header_value)
        except CookieError:
            continue
        yield from parsed.items()
