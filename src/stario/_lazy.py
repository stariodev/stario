"""Packages whose names load on first use (PEP 562), safe from any thread.

A package's `__init__` that imports its own submodules forms an import
cycle: importing `pkg.sub` first imports `pkg` while it holds the lock of
`pkg.sub`, and `pkg`'s init then waits for that same lock. Two threads that
start from the two ends deadlock (importlib raises `_DeadlockError`). So
every Stario package imports none of its submodules when it loads: it
installs a `__getattr__` that imports the module defining a name the first
time the name is read, and caches the value in the package.

`install` adds `__getattr__` and `__dir__` to the package's globals. The
package names its public names for type checkers in an
`if TYPE_CHECKING:` block, and defines no `__getattr__` they can see, so a
misspelt name is still an error for them.
"""

from __future__ import annotations

import sys
from collections.abc import Iterable, Mapping
from importlib import import_module
from types import ModuleType
from typing import Any


def load(package: str, name: str, module: str, attribute: str | None) -> Any:
    """Import `module` and return its `attribute` (the module itself if None).

    An `AttributeError` raised while the module runs is not a missing name:
    it is raised again as an `ImportError` chained to it, so `hasattr` and
    `from package import name` do not swallow it.
    """
    try:
        loaded = import_module(module)
    except AttributeError as exc:
        raise ImportError(
            f"importing {module} for {package}.{name} failed: {exc!r}",
            name=module,
        ) from exc
    return loaded if attribute is None else getattr(loaded, attribute)


def install(
    namespace: dict[str, Any],
    names: Mapping[str, str],
    submodules: Iterable[str] = (),
    *,
    shadowed: Iterable[str] = (),
) -> None:
    """Give a package lazy names.

    `names` maps a public name to the module that defines it, as
    `"pkg.module"` or `"pkg.module:attribute"` when the name differs.
    `submodules` are the submodules that read as attributes of the package.
    `shadowed` are names that are also submodules (`stario.markup.render`
    is both a module and a function): importing the submodule would set the
    package's attribute to the module, so the package keeps the name instead.
    """
    package = namespace["__name__"]
    table: dict[str, tuple[str, str | None]] = {}
    for public, target in names.items():
        module, _, attribute = target.partition(":")
        table[public] = (module, attribute or public)
    for sub in submodules:
        table.setdefault(sub, (f"{package}.{sub}", None))

    def __getattr__(name: str) -> Any:
        try:
            module, attribute = table[name]
        except KeyError:
            raise AttributeError(
                f"module {package!r} has no attribute {name!r}"
            ) from None
        value = load(package, name, module, attribute)
        namespace[name] = value
        return value

    def __dir__() -> list[str]:
        return sorted({*namespace, *table})

    namespace["__getattr__"] = __getattr__
    namespace["__dir__"] = __dir__
    keep = frozenset(shadowed)
    if keep:
        _keep_names(sys.modules[package], keep)


def _keep_names(module: ModuleType, keep: frozenset[str]) -> None:
    """Make the import system's `setattr(package, sub, submodule)` keep the name."""

    prefix = module.__name__ + "."

    class Package(ModuleType):
        def __setattr__(self, name: str, value: Any) -> None:
            # Only the submodule itself, as the import system sets it: any
            # other value (a mock, a module of a test's own) is set as given.
            if name in keep and value is sys.modules.get(prefix + name):
                # The name, as the eager `from .sub import sub` bound it.
                value = getattr(value, name)
            super().__setattr__(name, value)

    module.__class__ = Package
