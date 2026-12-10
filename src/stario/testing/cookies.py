"""Deprecated, removed in Stario 6.0: the 5.9 cookie helpers of `TestClient`.

Importing this module, and reading any name from it, warns with what to
write instead. The code is in `stario.testing._cookies` until 6.0.
"""

from typing import TYPE_CHECKING

from stario.testing import _shim

if TYPE_CHECKING:
    from stario.testing._cookies import (
        merge_cookie_jar,
        parse_set_cookie_headers,
        serialize_cookie_header,
    )

REPLACEMENTS = {
    "merge_cookie_jar": (
        "TestClient updates `client.cookies` from every response by itself, "
        "and stario.Client(cookies=True) keeps a "
        "stario.http.client.CookieJar in `client.cookies`. Removed in 6.0."
    ),
    "parse_set_cookie_headers": (
        "read `response.cookies` of a TestResponse, a TestStreamResponse or a "
        "stario.http.client.Response. With no response, only `Set-Cookie` lines "
        "(a stub Writer's headers): use stario.cookies.morsels_from_lines, as in "
        "`{name: m.value for name, m in morsels_from_lines(lines) if m.value}`. "
        "Removed in 6.0."
    ),
    "morsels_from_lines": (
        "stario.cookies.morsels_from_lines (the server's cookie helpers). "
        "Removed in 6.0."
    ),
    "serialize_cookie_header": (
        "no replacement: the client writes the Cookie header from "
        "`client.cookies` and the `cookies=` of a call. Removed in 6.0."
    ),
}

__all__ = ["merge_cookie_jar", "parse_set_cookie_headers", "serialize_cookie_header"]

_shim.install(globals(), "stario.testing._cookies", REPLACEMENTS)
