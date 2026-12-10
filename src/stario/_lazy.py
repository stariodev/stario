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

A name loads through `import_once`, which waits out two import races of
CPython instead of failing with `KeyError` or `ImportError` (see there).
"""

from __future__ import annotations

import sys
from collections.abc import Iterable, Mapping
from importlib import _bootstrap, import_module
from types import ModuleType
from typing import Any

# The importlib function whose `sys.modules[parent]` raises in the race.
_FIND_AND_LOAD = getattr(_bootstrap, "_find_and_load_unlocked", None)


def import_once(module: str) -> ModuleType:
    """`import_module(module)`, safe from CPython's import race.

    The race (CPython 3.14 and older, GIL and free-threaded builds): when a
    module finishes loading, `importlib._bootstrap._load_unlocked` runs
    `module = sys.modules.pop(name)` and then `sys.modules[name] = module`,
    to move the module to the end of `sys.modules`. Between the two
    statements the module is not in `sys.modules`. Thread A finishes
    `stario.telemetry`; thread B imports `stario.telemetry.core`. B saw the
    parent in `sys.modules` (still initializing), so it did not import it,
    and then reads `sys.modules["stario.telemetry"]` inside that gap:
    `KeyError`. Every package has the gap. Stario's packages load on first
    use, so two threads meet it there, not at `import stario`. Python 3.15
    waits for the parent first (hierarchical import locks).

    The `KeyError` leaves nothing behind: importlib removes every module
    whose load it stopped. So the import runs again after
    `import_module(parent)`, which waits for the thread still loading the
    parent, or raises the parent's own error if that load failed. Only that
    `KeyError` runs it again, once for each package: a package that is
    loaded stays loaded.

    The second race (CPython 3.12 and newer, free-threaded builds most):
    `from .noop import NoOpTracer` finds `noop` in `sys.modules` while
    thread B still runs its body, and waits for B's module lock. Before it
    waits, `_ModuleLock.has_deadlock` walks the wait graph without a
    snapshot: it reads one thread's wait, then the next thread's wait a
    moment later. A thread that finished one import and started the next
    in between joins two real waits into a cycle that never existed. The
    check raises `_DeadlockError`, `_lock_unlock_module` takes it as a
    circular import and hands back the module without waiting, and the
    import fails with "cannot import name ... from partially initialized
    module". Our failed load removed every module it ran, so a module
    that is still in `sys.modules` belongs to another thread's load:
    `import_module` waits for that thread, and the import runs again.
    A real circular import fails the same way the second time.
    """
    waited: set[str] = set()
    while True:
        try:
            return import_module(module)
        except KeyError as exc:
            other = _vanished_parent(exc)
            if other is None or other in waited:
                raise
        except ImportError as exc:
            other = _partial_elsewhere(exc)
            if other is None or other in waited:
                raise
        waited.add(other)
        import_module(other)


def _vanished_parent(exc: KeyError) -> str | None:
    """The package missing from `sys.modules`, if `exc` is the race above."""
    tb = exc.__traceback__
    if tb is None or _FIND_AND_LOAD is None:
        return None
    while tb.tb_next is not None:
        tb = tb.tb_next
    frame = tb.tb_frame
    if frame.f_code is not _FIND_AND_LOAD.__code__:
        return None
    parent = frame.f_locals.get("parent")
    return parent if exc.args == (parent,) else None


def _partial_elsewhere(exc: ImportError) -> str | None:
    """The module another thread is loading, if `exc` is the race above.

    A `from module import name` that failed names `module` in `exc.name`
    and `name` in `exc.name_from`.
    """
    module = exc.name
    if getattr(exc, "name_from", None) is None or module is None:
        return None
    return module if module in sys.modules else None


def load(package: str, name: str, module: str, attribute: str | None) -> Any:
    """Import `module` and return its `attribute` (the module itself if None).

    An `AttributeError` raised while the module runs is not a missing name:
    it is raised again as an `ImportError` chained to it, so `hasattr` and
    `from package import name` do not swallow it.
    """
    try:
        loaded = import_once(module)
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
