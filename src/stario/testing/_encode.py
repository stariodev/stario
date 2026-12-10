"""Request body encoding and response parsing of the 5.9 TestClient.

The code behind `stario.testing.encode`, deprecated and gone in 6.0.
"""

import zlib

from stario.http.client._cookies import parse_set_cookie_headers
from stario.http.client._encode import (
    FileData,
    FormData,
    QueryParamInput,
    _encode_multipart,
    _quote_disposition,
    encode_request_body,
    expand_pairs,
)
from stario.http.headers import Headers
from stario_cython.codecs import brotli_decompress, zstd_decompress

__all__ = [
    # Names 5.9's module exposed through its imports.
    "FileData",
    "FormData",
    "QueryParamInput",
    "_encode_multipart",
    "_quote_disposition",
    "decode_content_encoding",
    "encode_request_body",
    "expand_pairs",
    "parse_response_cookies",
    "parse_set_cookie_headers",
]


def decode_content_encoding(body: bytes, encoding: str | None) -> bytes:
    # HEAD responses carry Content-Encoding with an empty body; nothing to decode.
    if not encoding or not body:
        return body
    normalized = encoding.lower()
    if normalized == "gzip":
        return zlib.decompress(body, wbits=31)
    if normalized == "deflate":
        return zlib.decompress(body)
    if normalized == "br":
        return brotli_decompress(body)
    if normalized == "zstd":
        return zstd_decompress(body)
    raise RuntimeError(
        f"TestClient does not support Content-Encoding={encoding!r}; "
        "use Accept-Encoding that yields identity."
    )


def parse_response_cookies(headers: Headers) -> dict[str, str]:
    return parse_set_cookie_headers(headers.getlist("set-cookie"))
