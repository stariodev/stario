"""Deprecation warnings of `stario.testing`, shown at the caller's line."""

import importlib
import os
import warnings

# Warnings point at the first frame outside the stario package. The import
# system's bootstrap frames are skipped by `warnings` itself; the frame of
# `importlib.import_module` (a lazy package attribute) is skipped here.
_SKIP = (
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    os.path.abspath(importlib.__file__),
)


def warn_deprecated(message: str) -> None:
    """A DeprecationWarning at the first frame outside the stario package."""
    warnings.warn(message, DeprecationWarning, skip_file_prefixes=_SKIP)
