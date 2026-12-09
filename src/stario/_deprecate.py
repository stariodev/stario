"""The one way stario warns about a deprecated name, shown at the caller's line."""

import contextlib
import importlib
import os
import sys
import warnings

# Warnings point at the first frame outside the stario package. Also
# skipped: the import system's frozen bootstrap frames, the frame of
# `importlib.import_module` (a lazy package attribute) and `contextlib` (the
# `__aenter__` of `async with client.stream(...)`).
_SKIP = (
    os.path.dirname(os.path.abspath(__file__)) + os.sep,
    os.path.abspath(importlib.__file__),
    os.path.abspath(contextlib.__file__),
)


def _skipped(filename: str) -> bool:
    # `<frozen importlib._bootstrap>` and `..._bootstrap_external>`: the test
    # `warnings` itself uses for the import system's frames.
    return filename.startswith(_SKIP) or (
        "importlib" in filename and "_bootstrap" in filename
    )


def warn_deprecated(message: str, replacement: str | None = None) -> None:
    """A `DeprecationWarning` at the first frame outside the stario package.

    With one argument `message` is the whole text. With two, the text is
    `<message> is deprecated: <replacement>. Removed in 6.0.`
    """
    if replacement is not None:
        message = f"{message} is deprecated: {replacement}. Removed in 6.0."
    # The frame is found here rather than with `warnings.warn(...,
    # skip_file_prefixes=...)`: on Python 3.12 and 3.13 that stops at the
    # first skipped file after the import system's frames, so a module
    # loaded by `importlib.import_module` warned at `importlib/__init__.py`.
    frame = sys._getframe(1)
    while frame is not None and _skipped(frame.f_code.co_filename):
        frame = frame.f_back
    if frame is None:  # nothing outside stario on the stack
        warnings.warn(message, DeprecationWarning, stacklevel=2)
        return
    # What `warnings.warn` passes for that frame: its module name and
    # registry, so filters and "once"/"default" dedupe work the same.
    namespace = frame.f_globals
    warnings.warn_explicit(
        message,
        DeprecationWarning,
        frame.f_code.co_filename,
        frame.f_lineno,
        module=namespace.get("__name__", "<string>"),
        registry=namespace.setdefault("__warningregistry__", {}),
    )
