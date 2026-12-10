"""Deprecated, removed in Stario 6.0: the 5.9 request builder of `TestClient`.

`TestClient` builds requests with `stario.Client` and no longer uses this
module. Importing it, and reading any name from it, warns. Use
`stario.Client.build_request(...)` for the request a call would send, and
set each field with `request.headers.set(name, value)` to merge header
maps. The code is in `stario.testing._request` until 6.0.
"""

from typing import TYPE_CHECKING, Any

from stario._deprecate import warn_deprecated

if TYPE_CHECKING:
    from stario.testing._request import merge_headers, prepare_request

MESSAGE = (
    "stario.testing.request is deprecated: TestClient no longer uses it. Use "
    "stario.Client.build_request(...) for the request a call would send, and "
    "set each field with `request.headers.set(name, value)` to merge headers. "
    "Removed in 6.0."
)

warn_deprecated(MESSAGE)

__all__ = ["merge_headers", "prepare_request"]


if not TYPE_CHECKING:  # type checkers read the names above

    def __getattr__(name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        from stario.testing import _request

        try:
            value = getattr(_request, name)
        except AttributeError:
            raise AttributeError(
                f"module 'stario.testing.request' has no attribute {name!r}"
            ) from None
        warn_deprecated(MESSAGE)
        return value


def __dir__() -> list[str]:
    from stario.testing import _request

    return sorted({*globals(), *(n for n in dir(_request) if not n.startswith("__"))})
