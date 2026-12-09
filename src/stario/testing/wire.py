"""Deprecated, removed in Stario 6.0: the 5.9 HTTP/1.1 writer and reader.

`TestClient` runs on `stario.Client` and `AppTransport` and no longer uses
this module. Importing it, and reading any name from it, warns. Use
`TestClient` for an app in a test, or `stario.Client` with
`stario.http.client.AppTransport(app)` for an app in memory. The code is
in `stario.testing._wire` until 6.0.
"""

from typing import TYPE_CHECKING, Any

from stario.testing._deprecated import warn_deprecated

if TYPE_CHECKING:
    from stario.testing._wire import (
        Exchange,
        MemoryTransport,
        ResponseReader,
        open_exchange,
        request_bytes,
    )

MESSAGE = (
    "stario.testing.wire is deprecated: TestClient no longer uses it. Use "
    "TestClient, or stario.Client with stario.http.client.AppTransport(app) "
    "for an app in memory. Removed in 6.0."
)

warn_deprecated(MESSAGE)

__all__ = [
    "Exchange",
    "MemoryTransport",
    "ResponseReader",
    "open_exchange",
    "request_bytes",
]


if not TYPE_CHECKING:  # type checkers read the names above

    def __getattr__(name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        from stario.testing import _wire

        try:
            value = getattr(_wire, name)
        except AttributeError:
            raise AttributeError(
                f"module 'stario.testing.wire' has no attribute {name!r}"
            ) from None
        warn_deprecated(MESSAGE)
        return value


def __dir__() -> list[str]:
    from stario.testing import _wire

    return sorted({*globals(), *(n for n in dir(_wire) if not n.startswith("__"))})
