"""Reading `Set-Cookie` lines, shared by the server helpers and the client.

Its own module so the client does not import `stario.cookies`, which loads
`hashlib`, `hmac` and the server's request and writer types.
"""

import http.cookies
from collections.abc import Iterable, Iterator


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
