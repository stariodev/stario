"""The lazy package names (`stario._lazy`) behave as the eager imports did."""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
import textwrap
import types
from pathlib import Path

import pytest

# The submodules that were attributes after `import <package>` at 0d2fa4b,
# when every package init imported its submodules. Each still is one.
SUBMODULES = {
    "stario": [
        "_env",
        "exceptions",
        "filesystem",
        "http",
        "json",
        "markup",
        "relay",
        "telemetry",
    ],
    "stario.http": [
        "app",
        "bootstrap",
        "compression",
        "config",
        "context",
        "dispatch",
        "drain",
        "headers",
        "host",
        "invoke",
        "middleware",
        "query",
        "redirect",
        "request",
        "route",
        "segment",
        "server",
        "sharing",
        "tls",
        "writer",
    ],
    "stario.http.client": [
        "app",
        "client",
        "cookies",
        "dial",
        "encode",
        "errors",
        "h1",
        "h2",
        "models",
        "pool",
        "proxy",
        "transport",
        "types",
    ],
    "stario.markup": ["attributes", "escape", "html", "slots", "svg", "tag", "types"],
    "stario.telemetry": ["core", "env", "formatters", "noop", "spans"],
    "stario.datastar": [
        "_jsevents",
        "actions",
        "attributes",
        "debug",
        "format",
        "signals",
        "sse",
        "tags",
    ],
    "stario.testing": [
        "client",
        "load",
        "models",
        "pages",
        "response",
        "tracer",
        "vtime",
    ],
    "stario.forms": ["_multipart", "form", "read"],
}


def _child(code: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.mark.parametrize("package", sorted(SUBMODULES))
def test_submodules_are_attributes_of_their_package(package: str) -> None:
    code = f"""
        import importlib, types
        package = importlib.import_module({package!r})
        for name in {SUBMODULES[package]!r}:
            value = getattr(package, name)
            assert isinstance(value, types.ModuleType), (name, value)
            assert value.__name__ == {package!r} + "." + name, value
        """
    done = _child(code)
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize("package", sorted(SUBMODULES))
def test_dir_lists_every_public_name(package: str) -> None:
    module = importlib.import_module(package)
    listed = set(dir(module))
    assert set(module.__all__) <= listed
    assert set(SUBMODULES[package]) <= listed
    for name in module.__all__:
        assert getattr(module, name) is not None


def test_a_missing_name_is_an_attribute_error() -> None:
    import stario
    import stario.http
    import stario.http.client
    import stario.markup

    missing = "NoSuchName"  # a variable: type checkers reject the attribute
    for module in (stario, stario.http, stario.http.client, stario.markup):
        assert not hasattr(module, missing)
        with pytest.raises(AttributeError, match=missing):
            getattr(module, missing)


def test_a_shadowed_name_stays_the_function() -> None:
    """`stario.markup.render` is a module and a function: the package keeps
    the function even when the module is imported first."""
    done = _child(
        """
        import stario.markup.render
        import stario.markup.baked
        from stario.markup import baked, render
        import stario.markup
        assert callable(render) and not isinstance(render, type(stario))
        assert stario.markup.render is render and stario.markup.baked is baked
        """
    )
    assert done.returncode == 0, done.stderr


def test_a_shadowed_name_takes_any_other_value_as_given() -> None:
    done = _child(
        """
        import types
        import stario.markup as markup
        from stario.markup import render
        fake = types.ModuleType("fake")
        markup.render = fake
        assert markup.render is fake
        markup.render = render
        assert markup.render is render
        markup.baked = 42
        assert markup.baked == 42
        """
    )
    assert done.returncode == 0, done.stderr


def test_an_attribute_error_inside_a_lazy_module_is_not_hidden(tmp_path: Path) -> None:
    """An AttributeError raised while the module of a name runs is an
    ImportError chained to it: `hasattr` and `from x import y` show it."""
    package = tmp_path / "lazypkg"
    package.mkdir()
    (package / "__init__.py").write_text(
        "from stario._lazy import install\n"
        "install(globals(), {'Thing': 'lazypkg.broken'}, ('broken',))\n"
    )
    (package / "broken.py").write_text("import os\nos.no_such_function()\n")
    done = _child(
        f"""
        import sys
        sys.path.insert(0, {str(tmp_path)!r})
        import lazypkg
        try:
            hasattr(lazypkg, "Thing")
        except ImportError as exc:
            assert isinstance(exc.__cause__, AttributeError), exc.__cause__
            assert "no_such_function" in str(exc), exc
        else:
            raise SystemExit("hasattr swallowed it")
        sys.modules.pop("lazypkg.broken", None)
        try:
            from lazypkg import Thing
        except ImportError as exc:
            assert isinstance(exc.__cause__, AttributeError), exc.__cause__
        assert not hasattr(lazypkg, "Other")
        """
    )
    assert done.returncode == 0, done.stdout + done.stderr


def test_the_root_does_not_hide_an_attribute_error_either() -> None:
    done = _child(
        """
        import importlib.abc, importlib.machinery, sys

        class Broken(importlib.abc.MetaPathFinder, importlib.abc.Loader):
            def find_spec(self, name, path, target=None):
                if name == "stario.relay":
                    return importlib.machinery.ModuleSpec(name, self)
            def create_module(self, spec):
                return None
            def exec_module(self, module):
                raise AttributeError("raised while stario.relay runs")

        sys.meta_path.insert(0, Broken())
        import stario
        try:
            from stario import Relay
        except ImportError as exc:
            assert isinstance(exc.__cause__, AttributeError), repr(exc.__cause__)
            assert "while stario.relay runs" in str(exc)
        else:
            raise SystemExit("no error")
        """
    )
    assert done.returncode == 0, done.stdout + done.stderr


def test_without_installed_metadata_import_stario_fails_as_before(
    tmp_path: Path,
) -> None:
    """The version is read at import, so a copy with no metadata fails there
    (PackageNotFoundError), not later in a lazy name."""
    import stario
    import stario_cython

    for module in (stario, stario_cython):
        source = Path(module.__file__).parent
        (tmp_path / source.name).symlink_to(source, target_is_directory=True)
    done = subprocess.run(
        [sys.executable, "-S", "-c", "import stario"],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(tmp_path)},
    )
    assert done.returncode != 0
    assert "PackageNotFoundError" in done.stderr, done.stderr


def test_the_version_matches_importlib_metadata() -> None:
    from importlib.metadata import version

    import stario

    assert stario.__version__ == version("stario")
    assert isinstance(stario.__version__, str)


def test_lazy_modules_are_modules() -> None:
    import stario

    assert isinstance(stario.h, types.ModuleType)
    assert stario.h.__name__ == "stario.markup.html"
