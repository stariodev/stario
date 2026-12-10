"""Deprecated, removed in Stario 6.0: the 5.9 body encoding of `TestClient`.

Importing this module, and reading any name from it, warns with what to
write instead. The code is in `stario.testing._encode` until 6.0.
"""

from typing import TYPE_CHECKING

from stario.testing import _shim

if TYPE_CHECKING:
    from stario.testing._encode import (
        _encode_multipart,
        _quote_disposition,
        decode_content_encoding,
        encode_request_body,
        expand_pairs,
        parse_response_cookies,
    )

_BODY = (
    "stario.Client.build_request(method, url, json=..., data=..., files=...) "
    "encodes the body of a call. Removed in 6.0."
)

REPLACEMENTS = {
    "decode_content_encoding": (
        "no replacement: the client decodes Content-Encoding by itself. Removed in 6.0."
    ),
    "encode_request_body": _BODY,
    "expand_pairs": _BODY,
    "parse_response_cookies": (
        "read `response.cookies` of a TestResponse, a TestStreamResponse or a "
        "stario.http.client.Response. Removed in 6.0."
    ),
    "parse_set_cookie_headers": (
        "read `response.cookies` of a TestResponse, a TestStreamResponse or a "
        "stario.http.client.Response. With no response, only `Set-Cookie` lines "
        "(a stub Writer's headers): use stario.cookies.morsels_from_lines, as in "
        "`{name: m.value for name, m in morsels_from_lines(lines) if m.value}`. "
        "Removed in 6.0."
    ),
    "FileData": "a type alias with no public replacement. Removed in 6.0.",
    "FormData": "a type alias with no public replacement. Removed in 6.0.",
    "QueryParamInput": "a type alias with no public replacement. Removed in 6.0.",
    "_encode_multipart": "a private helper with no replacement. Removed in 6.0.",
    "_quote_disposition": "a private helper with no replacement. Removed in 6.0.",
}

__all__ = [
    "_encode_multipart",
    "_quote_disposition",
    "decode_content_encoding",
    "encode_request_body",
    "expand_pairs",
    "parse_response_cookies",
]

_shim.install(globals(), "stario.testing._encode", REPLACEMENTS)
