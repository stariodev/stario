"""Deprecated, removed in Stario 6.0: the 5.9 type aliases of `TestClient`.

Importing this module, and reading any name from it, warns. The aliases
have no public replacement: annotate with `Mapping[str, str]` and the like.
`Headers` is imported from `stario.http.headers`.
The code is in `stario.testing._types` until 6.0.
"""

from typing import TYPE_CHECKING

from stario.testing import _shim

if TYPE_CHECKING:
    from stario.testing._types import (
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

_NAMES = (
    "CookieMap",
    "FileData",
    "FileValue",
    "FormData",
    "FormValue",
    "HeaderMap",
    "QueryParamInput",
    "QueryScalar",
    "QueryValue",
)

REPLACEMENTS = {
    name: "a type alias with no public replacement. Removed in 6.0." for name in _NAMES
}
REPLACEMENTS["Headers"] = "import it from stario.http.headers. Removed in 6.0."

__all__ = [
    "CookieMap",
    "FileData",
    "FileValue",
    "FormData",
    "FormValue",
    "HeaderMap",
    "QueryParamInput",
    "QueryScalar",
    "QueryValue",
]

_shim.install(globals(), "stario.testing._types", REPLACEMENTS)
