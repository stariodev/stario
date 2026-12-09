"""The one way stario warns about a deprecated name, shown at the caller's line."""

import contextlib
import importlib
import os
import warnings

# Warnings point at the first frame outside the stario package. The import
# system's bootstrap frames are skipped by `warnings` itself; the frame of
# `importlib.import_module` (a lazy package attribute) is skipped here, and
# so is `contextlib` (the `__aenter__` of `async with client.stream(...)`).
_SKIP = (
    os.path.dirname(os.path.abspath(__file__)) + os.sep,
    os.path.abspath(importlib.__file__),
    os.path.abspath(contextlib.__file__),
)


def warn_deprecated(message: str, replacement: str | None = None) -> None:
    """A `DeprecationWarning` at the first frame outside the stario package.

    With one argument `message` is the whole text. With two, the text is
    `<message> is deprecated: <replacement>. Removed in 6.0.`
    """
    if replacement is not None:
        message = f"{message} is deprecated: {replacement}. Removed in 6.0."
    warnings.warn(message, DeprecationWarning, skip_file_prefixes=_SKIP)
