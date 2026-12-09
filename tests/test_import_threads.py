"""First use of Stario's lazy names from many threads at once.

Every package loads its names on first use (`stario._lazy`). A package init
that imported its own submodules would form an import cycle, and two
threads starting from its two ends deadlock (importlib raises
`_DeadlockError`). Each child process here starts N threads behind a
barrier; each thread reads every public name of every package, and runs the
import lines of an app and its tests, in its own random order, then makes an
App and sends one request through TestClient. Any exception, or two threads
seeing different objects for one name, fails the child. A child is a fresh
interpreter, so every name is a first use.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

PACKAGES = (
    "stario",
    "stario.datastar",
    "stario.forms",
    "stario.http",
    "stario.http.client",
    "stario.markup",
    "stario.telemetry",
    "stario.testing",
)

_CHILD = r"""
import asyncio, importlib, random, sys, threading, traceback

seed, threads = int(sys.argv[1]), int(sys.argv[2])
packages = sys.argv[3].split(",")
import stario  # only the root, as an app's first line would

LINES = [
    "from stario import App, Context, Route, Span, Writer, h",
    "from stario import serve",
    "from stario.testing import TestClient",
    "from stario.http.client import Client",
    "from stario.http.client import AppTransport",
    "from stario.datastar import at, data, SSE",
    "from stario.markup import render, baked",
    "from stario.telemetry.noop import NoOpTracer",
    "from stario.forms import read_form",
    "import stario.markup.render",
    "import stario.telemetry.spans",
    "import stario.http.client._models",
]
barrier = threading.Barrier(threads)
seen = [None] * threads
errors = []

def work(i):
    try:
        rng = random.Random(seed * 1000 + i)
        steps = [("line", line) for line in LINES]
        steps += [("pkg", p) for p in packages]
        rng.shuffle(steps)
        barrier.wait()
        got = {}
        for kind, what in steps:
            if kind == "line":
                exec(what, {})
                continue
            module = importlib.import_module(what)
            names = list(module.__all__)
            rng.shuffle(names)
            for name in names:
                got[(what, name)] = getattr(module, name)
        from stario import App, Route
        from stario.testing import TestClient

        async def home(c, w):
            w.json({"i": i})

        async def go():
            app = App()
            app.add(Route("GET /"), home)
            async with TestClient(app) as client:
                response = await client.get("/")
                assert response.json() == {"i": i}, response.content

        asyncio.run(go())
        seen[i] = got
    except BaseException:
        errors.append(traceback.format_exc())

workers = [threading.Thread(target=work, args=(i,)) for i in range(threads)]
for t in workers:
    t.start()
for t in workers:
    t.join()
if errors:
    print(errors[0])
    sys.exit(1)
for other in seen[1:]:
    for key, value in seen[0].items():
        if other[key] is not value:
            print("two objects for", key)
            sys.exit(1)
from stario.markup import render
assert callable(render), render  # the function, not the submodule
print("ok")
"""


def _run(seed: int, threads: int) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", _CHILD, str(seed), str(threads), ",".join(PACKAGES)],
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "STARIO_TRACER": "noop"},
    )


@pytest.mark.parametrize("seed", range(int(os.environ.get("STARIO_IMPORT_RACES", 12))))
def test_first_use_of_lazy_names_from_many_threads(seed: int) -> None:
    done = _run(seed, threads=8)
    output = done.stdout[-3000:] + done.stderr[-3000:]
    assert done.returncode == 0, output
    assert done.stdout.strip() == "ok", output


def _cycles(src: Path) -> list[list[str]]:
    """Cycles in the module-level import graph of `stario`, with the edge from
    a submodule to its package that importing it implies."""
    import ast

    modules: dict[str, Path] = {}
    for path in (src / "stario").rglob("*.py"):
        parts = list(path.relative_to(src).with_suffix("").parts)
        if parts[-1] == "__init__":
            parts.pop()
        modules[".".join(parts)] = path

    def imports(body: list[ast.stmt]) -> list[ast.stmt]:
        out: list[ast.stmt] = []
        for node in body:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                out.append(node)
            elif isinstance(node, ast.If):
                if "TYPE_CHECKING" in ast.unparse(node.test):
                    if ast.unparse(node.test).startswith("not "):
                        out += imports(node.body)
                    out += imports(node.orelse)
                else:
                    out += imports(node.body) + imports(node.orelse)
            elif isinstance(node, ast.Try):
                out += imports(node.body) + imports(node.finalbody)
                for handler in node.handlers:
                    out += imports(handler.body)
        return out

    edges: dict[str, set[str]] = {name: set() for name in modules}
    for name, path in modules.items():
        package = name if path.name == "__init__.py" else name.rpartition(".")[0]
        for node in imports(ast.parse(path.read_bytes()).body):
            targets: list[str] = []
            if isinstance(node, ast.Import):
                targets = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                base = node.module or ""
                if node.level:
                    up = package.split(".")[: len(package.split(".")) - node.level + 1]
                    base = ".".join(up + ([node.module] if node.module else []))
                targets = [base] + [f"{base}.{alias.name}" for alias in node.names]
            edges[name] |= {t for t in targets if t in modules and t != name}
        if "." in name:
            edges[name].add(name.rpartition(".")[0])

    found: list[list[str]] = []
    state: dict[str, int] = {}

    def visit(node: str, path: list[str]) -> None:
        state[node] = 1
        for nxt in sorted(edges[node]):
            if state.get(nxt) == 1:
                found.append([*path[path.index(nxt) :], nxt])
            elif nxt not in state:
                visit(nxt, [*path, nxt])
        state[node] = 2

    for start in sorted(modules):
        if start not in state:
            visit(start, [start])
    return found


def test_no_import_cycle_between_a_package_and_its_submodules() -> None:
    """The cause of the deadlock above: no cycle in the import graph."""
    assert _cycles(Path(__file__).resolve().parents[1] / "src") == []


WRONG = {
    "stario": "Apps",
    "stario.datastar": "SSEE",
    "stario.forms": "read_from",
    "stario.http": "Rotuer",
    "stario.http.client": "Clinet",
    "stario.markup": "rendr",
    "stario.telemetry": "Spn",
    "stario.testing": "TestClinet",
}
# Misspelt attributes of the modules (names and submodules).
WRONG_ATTRIBUTES = ["Reqest", "Ruoter", "markupp", "dispatchh"]


def _names_file(tmp_path: Path) -> Path:
    lines = [f"from {package} import {name}" for package, name in WRONG.items()]
    lines += [
        "import stario",
        "import stario.http",
        "a = stario.Reqest",
        "b = stario.http.Ruoter",
        "c = stario.markupp",
        "d = stario.http.dispatchh",
        # The real names: none of these is an error.
        "from stario import App, Client, Relay, Span, __version__, h, serve",
        "from stario.datastar import SSE, at, data",
        "from stario.forms import read_form",
        "from stario.http import Router, Writer",
        "from stario.http.client import AppTransport, Transport",
        "from stario.markup import baked, render",
        "from stario.telemetry import Span as S, tracer_from_env",
        "from stario.testing import TestClient",
        "e = stario.http.Request",
        # Submodules that were attributes at 0d2fa4b, after `import stario`.
        "f = stario.markup.render",
        "g = stario.telemetry.Span",
        "i = stario.http.dispatch.Router",
        "j = stario.json.dumps",
    ]
    checked = tmp_path / "names.py"
    checked.write_text("\n".join(lines) + "\n")
    return checked


def _check_reported(errors: list[str], output: str) -> None:
    for name in [*WRONG.values(), *WRONG_ATTRIBUTES]:
        assert any(name in line for line in errors), (name, output)
    assert len(errors) == len(WRONG) + len(WRONG_ATTRIBUTES), output


def test_a_misspelt_lazy_name_is_a_type_error(tmp_path: Path) -> None:
    """Type checkers see the names and the submodules, not a `__getattr__`
    that accepts any name (pyrefly, the checker the repo uses)."""
    import shutil

    pyrefly = shutil.which("pyrefly", path=str(Path(sys.executable).parent))
    if pyrefly is None:
        pytest.skip("pyrefly is not installed")
    root = Path(__file__).resolve().parents[1]
    done = subprocess.run(
        [
            pyrefly,
            "check",
            "-c",
            str(root / "pyproject.toml"),
            str(_names_file(tmp_path)),
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    errors = [line for line in done.stdout.splitlines() if line.startswith("ERROR")]
    _check_reported(errors, done.stdout)


def test_pyright_agrees(tmp_path: Path) -> None:
    """The same with pyright, when `uvx` has it cached (never downloads)."""
    import json
    import shutil

    uvx = shutil.which("uvx")
    if uvx is None:
        pytest.skip("uvx is not installed")
    src = Path(__file__).resolve().parents[1] / "src"
    (tmp_path / "pyrightconfig.json").write_text(json.dumps({"extraPaths": [str(src)]}))
    checked = _names_file(tmp_path)
    pyright = [uvx, "--offline", "--from", "pyright", "pyright"]

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                [*pyright, *args],
                capture_output=True,
                text=True,
                timeout=120,
                cwd=tmp_path,
            )
        except subprocess.TimeoutExpired:
            pytest.skip("pyright did not answer in time")

    # uvx exits 1 with nothing on stdout when pyright is not in its cache,
    # the same code pyright uses for "found errors": ask its version first.
    probe = run("--version")
    if probe.returncode != 0 or not probe.stdout.startswith("pyright "):
        pytest.skip(
            f"pyright is not available offline: {(probe.stdout + probe.stderr)[-300:]}"
        )
    done = run(str(checked))
    if done.returncode not in (0, 1):  # 2 and up: pyright itself failed
        pytest.skip(f"pyright did not run: {(done.stdout + done.stderr)[-300:]}")
    errors = [line for line in done.stdout.splitlines() if " - error: " in line]
    _check_reported(errors, done.stdout)
