"""Deprecated, removed in Stario 6.0: `xxh64` moved into `stario_cython.codecs`.

5.9 had its own extension module here. Reading `xxh64` from this module
returns the same type, with a warning at the caller's line.
"""

import os
import warnings
from typing import Any

# This package is not under `stario/`, so the shared helper would point at
# this file: skip it here, and let the warning land on the caller.
_SKIP = (os.path.dirname(os.path.abspath(__file__)) + os.sep,)

__all__ = ["xxh64"]  # noqa: F822 (served by __getattr__ below)


def __getattr__(name: str) -> Any:
    if name != "xxh64":
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from stario_cython.codecs import xxh64

    warnings.warn(
        "stario_cython.xxh64 is deprecated: import xxh64 from stario_cython.codecs. "
        "Removed in 6.0.",
        DeprecationWarning,
        skip_file_prefixes=_SKIP,
    )
    return xxh64
