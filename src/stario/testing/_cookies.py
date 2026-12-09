"""Cookie wire helpers of the 5.9 TestClient (request `Cookie`, response `Set-Cookie`).

The code behind `stario.testing.cookies`, deprecated and gone in 6.0.
"""

from stario._cookie_lines import morsels_from_lines
from stario.http.client._cookies import (
    parse_set_cookie_headers,
    serialize_cookie_header,
)
from stario.http.headers import Headers

__all__ = ["merge_cookie_jar", "parse_set_cookie_headers", "serialize_cookie_header"]


def merge_cookie_jar(jar: dict[str, str], headers: Headers) -> None:
    """Apply `Set-Cookie` response headers to a client cookie jar."""
    for name, morsel in morsels_from_lines(headers.getlist("set-cookie")):
        if morsel["max-age"] == "0" or morsel.value == "":
            jar.pop(name, None)
        else:
            jar[name] = morsel.value
