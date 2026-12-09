"""Type aliases of the 5.9 TestClient: the code behind `stario.testing.types`, gone in 6.0."""

from stario.http.client._encode import (
    CookieMap,
    FileData,
    FileValue,
    FormData,
    FormValue,
    HeaderMap,
    QueryParamInput,
    QueryScalar,
    QueryValue,
)
from stario.http.headers import Headers

__all__ = [
    "CookieMap",
    "FileData",
    "FileValue",
    "FormData",
    "FormValue",
    "HeaderMap",
    "Headers",  # 5.9's module exposed it through its import
    "QueryParamInput",
    "QueryScalar",
    "QueryValue",
]
