"""The shared mechanism of the deprecated 5.9 modules that name their replacements.

A module warns when it loads and again for each name read from it, with the
text of that name. The code lives in a private module until 6.0.
"""

import importlib
from collections.abc import Mapping
from typing import Any

from stario._deprecate import warn_deprecated


def install(
    namespace: dict[str, Any], private: str, replacements: Mapping[str, str]
) -> None:
    """Make the module `namespace` a shim over `private`.

    `replacements` maps each name to what to write instead, ending in
    `Removed in 6.0.` (the module warns with it on first use of the name).
    """
    module = namespace["__name__"]
    warn_deprecated(
        f"{module} is deprecated: read each name's warning for what to "
        "write instead. Removed in 6.0."
    )

    def __getattr__(name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        if name not in replacements:
            raise AttributeError(f"module {module!r} has no attribute {name!r}")
        value = getattr(importlib.import_module(private), name)
        warn_deprecated(f"{module}.{name} is deprecated: {replacements[name]}")
        return value

    def __dir__() -> list[str]:
        return sorted({*namespace, *replacements})

    namespace["__getattr__"] = __getattr__
    namespace["__dir__"] = __dir__
