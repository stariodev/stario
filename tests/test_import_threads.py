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

CPython 3.14 and older have an import race of their own: a package is out of
`sys.modules` for a moment after its init runs, and a thread importing a
submodule then gets `KeyError` (see `stario._lazy.import_once`). A lazy name
waits it out, so a lazy name never fails with it. A plain `import` line can
still meet it, as with any package; the child then waits for that package,
runs the step again, and reports the race on stderr. Any other error, and
that race inside a lazy load, fails the child.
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
import asyncio, importlib, os, random, sys, threading, traceback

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
races = []
LAZY = os.path.join("stario", "_lazy.py")

def cpython_race(exc):
    # The package CPython's import race took out of sys.modules, if `exc` is
    # that race in a plain import (a lazy load waits it out: stario._lazy).
    if type(exc) is not KeyError:
        return None
    frames = traceback.extract_tb(exc.__traceback__)
    last = frames[-1]
    if last.name != "_find_and_load_unlocked" or "importlib._bootstrap" not in last.filename:
        return None
    if any(f.filename.endswith(LAZY) for f in frames):
        return None
    return exc.args[0]

def step(i, run):
    for attempt in range(3):
        try:
            return run()
        except KeyError as exc:
            package = cpython_race(exc)
            if package is None or attempt == 2:
                raise
            races.append(f"thread {i}: {package} was out of sys.modules")
            importlib.import_module(package)  # wait for the thread loading it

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
                step(i, lambda: exec(what, {}))
                continue
            module = step(i, lambda: importlib.import_module(what))
            names = list(module.__all__)
            rng.shuffle(names)
            for name in names:
                got[(what, name)] = step(i, lambda: getattr(module, name))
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
        errors.append(f"thread {i}:\n{traceback.format_exc()}")

workers = [threading.Thread(target=work, args=(i,)) for i in range(threads)]
for t in workers:
    t.start()
for t in workers:
    t.join()
for race in races:
    print("CPython import race, step run again:", race, file=sys.stderr)
if errors:
    # Every thread's error: one thread's failed import can surface in
    # another thread as a different error (a parent missing from sys.modules).
    print("\n".join(errors))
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
    output = done.stdout[-20000:] + done.stderr[-3000:]
    assert done.returncode == 0, output
    assert done.stdout.strip() == "ok", output


# Thread A imports `stario.telemetry`; thread B reads `stario.Context`, whose
# module imports `stario.telemetry.core`. Trace functions hold each thread at
# one line of `importlib._bootstrap` to force the order of CPython's race:
# B passes `if parent not in sys.modules` while A runs the package init, then
# reads `sys.modules[parent]` after A's `sys.modules.pop(spec.name)` and
# before A puts the module back: `KeyError: 'stario.telemetry'` on CPython
# 3.14 and older. `stario._lazy.import_once` then waits for A and imports
# again, so B gets its name. Python 3.15 makes B wait for A before the lookup,
# and each thread holds for at most `HOLD` seconds when the other never comes.
_FORCED = r"""
import importlib._bootstrap as bootstrap, os, sys, sysconfig, threading, time, traceback

HOLD = 0.5
INIT = os.path.join("stario", "telemetry", "__init__.py")
import stario  # only the root: stario.telemetry is not loaded yet


# The frozen importlib keeps the line numbers of its source file.
SOURCE = os.path.join(sysconfig.get_path("stdlib"), "importlib", "_bootstrap.py")
try:
    with open(SOURCE, encoding="utf-8") as f:
        SOURCE_LINES = f.read().splitlines()
except OSError:
    print("skip: no source for importlib._bootstrap")
    sys.exit(0)


def first_line(function, text):
    start = function.__code__.co_firstlineno
    for number in range(start, len(SOURCE_LINES) + 1):
        line = SOURCE_LINES[number - 1]
        if number > start and line.startswith("def "):
            break
        if text in line:
            return number
    print("skip: importlib changed:", function.__name__, text)
    sys.exit(0)


# The lookup of the parent before the submodule loads (a second one follows
# it, after the load).
B_LINE = first_line(bootstrap._find_and_load_unlocked, "parent_module = sys.modules[parent]")
# The line after the pop: the module is out of sys.modules.
A_LINE = first_line(bootstrap._load_unlocked, "sys.modules.pop(spec.name)") + 1

b_at_lookup = threading.Event()
a_in_gap = threading.Event()


def trace_a(frame, event, arg):
    code = frame.f_code
    if event == "call" and code.co_filename.endswith(INIT):
        b_at_lookup.wait(HOLD)  # B looks up the parent while A runs its init
    if code.co_name != "_load_unlocked":
        return None

    def local(frame, event, arg):
        if event == "line" and frame.f_lineno == A_LINE and frame.f_locals["spec"].name == "stario.telemetry":
            a_in_gap.set()
            time.sleep(0.2)
        return local

    return local


def trace_b(frame, event, arg):
    if frame.f_code.co_name != "_find_and_load_unlocked":
        return None

    def local(frame, event, arg):
        if event == "line" and frame.f_lineno == B_LINE and frame.f_locals["name"] == "stario.telemetry.core":
            b_at_lookup.set()
            a_in_gap.wait(HOLD)
        return local

    return local


errors = []


def a():
    sys.settrace(trace_a)
    try:
        import stario.telemetry
    except BaseException:
        errors.append("A: " + traceback.format_exc())


def b():
    sys.settrace(trace_b)
    while "stario.telemetry" not in sys.modules:
        time.sleep(0.001)
    try:
        stario.Context
    except BaseException:
        errors.append("B: " + traceback.format_exc())


threads = [threading.Thread(target=a), threading.Thread(target=b)]
for t in threads:
    t.start()
for t in threads:
    t.join()
print("\n".join(errors) or "ok")
"""


def test_a_lazy_name_waits_for_a_package_another_thread_is_loading() -> None:
    done = subprocess.run(
        [sys.executable, "-c", _FORCED],
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, "STARIO_TRACER": "noop"},
    )
    output = done.stdout + done.stderr
    if done.stdout.startswith("skip:"):
        pytest.skip(done.stdout.strip())
    assert done.returncode == 0, output
    assert done.stdout.strip() == "ok", output


# importlib's deadlock check sees a cycle that is not there. T loads
# `stario.telemetry.spans`; B loads `noop` and waits for `spans` (owner T);
# D loads `stario.http.server`, whose `env` runs `from .noop import
# NoOpTracer`, and checks for a deadlock before it waits for B: B waits for
# `spans`, owned by T. Trace functions hold D there while T finishes `spans`
# (B goes on into noop's body and holds) and T asks for `stario.http.server`,
# owned by D. D's check goes on: T waits for D, a "cycle". The real waits are
# T -> D -> B, and B runs. `_lock_unlock_module` takes the `_DeadlockError`
# as a circular import and gives D the partial `noop`: "cannot import name
# 'NoOpTracer' from partially initialized module". `stario._lazy.import_once`
# waits for B and imports again.
_FALSE_DEADLOCK = r"""
import importlib._bootstrap as bootstrap, os, sys, threading, time, traceback

HOLD = 5.0
import stario
if not hasattr(bootstrap, "_has_deadlocked"):
    print("skip: importlib changed: no _has_deadlocked")
    sys.exit(0)
# What the four modules need, so the threads load only those four.
import asyncio, contextlib, contextvars, dataclasses, pathlib, signal, socket, stat, sysconfig, uuid
import stario._env, stario.exceptions, stario.http.drain, stario.telemetry.core, stario.telemetry.formatters
for name in ("stario.http.server", "stario.telemetry.env", "stario.telemetry.noop", "stario.telemetry.spans"):
    assert name not in sys.modules, name

ROOT = os.path.dirname(stario.__file__)


def line_of(relative, start):
    path = os.path.join(ROOT, *relative.split("/"))
    with open(path, encoding="utf-8") as f:
        for number, line in enumerate(f, 1):
            if line.startswith(start):
                return path, number
    print("skip: no line", relative, start)
    sys.exit(0)


SPANS = line_of("telemetry/spans.py", "from .core import")
NOOP = line_of("telemetry/noop.py", "_NOOP_SPAN_ID =")
WALK = bootstrap._has_deadlocked.__code__
events = {n: threading.Event() for n in ("t_held", "t_go", "b_held", "b_go", "d_held", "d_go")}
ident = {}
errors = []


def hold(held, go):
    events[held].set()
    events[go].wait(HOLD)


def trace(frame, event, arg):
    me = threading.current_thread().name
    if event == "call":
        if (
            me == "D"
            and frame.f_code is WALK
            and frame.f_locals.get("candidate_ids") == [ident.get("T")]
            and not events["d_held"].is_set()
        ):
            hold("d_held", "d_go")  # D read: B waits for spans, spans' owner is T
            return None
        return trace if frame.f_code.co_filename in (SPANS[0], NOOP[0]) else None
    if event == "line":
        where = (frame.f_code.co_filename, frame.f_lineno)
        if me == "T" and where == SPANS and not events["t_held"].is_set():
            hold("t_held", "t_go")
        if me == "B" and where == NOOP and not events["b_held"].is_set():
            hold("b_held", "b_go")
    return trace


def run(name, *lines):
    ident[name] = threading.get_ident()
    try:
        for line in lines:
            exec(line, {})
    except BaseException:
        errors.append(f"{name}: " + traceback.format_exc())


def waits_for(name, module):
    locks = bootstrap._blocking_on.get(ident.get(name)) or []
    return any(lock.name == module for lock in locks)


def until(check):
    end = time.monotonic() + HOLD
    while not check() and time.monotonic() < end:
        time.sleep(0.001)
    return check()


threading.settrace(trace)
t = threading.Thread(target=run, name="T", args=("T", "import stario.telemetry.spans", "from stario import serve"))
b = threading.Thread(target=run, name="B", args=("B", "from stario.telemetry.noop import NoOpTracer"))
d = threading.Thread(target=run, name="D", args=("D", "from stario import serve"))
t.start()
reached = events["t_held"].wait(HOLD)
b.start()
reached = reached and until(lambda: waits_for("B", "stario.telemetry.spans"))
d.start()
reached = reached and events["d_held"].wait(HOLD)
events["t_go"].set()
reached = reached and events["b_held"].wait(HOLD)
reached = reached and until(lambda: waits_for("T", "stario.http.server"))
events["d_go"].set()
time.sleep(0.2)  # D fails now without the fix
events["b_go"].set()
for thread in (t, b, d):
    thread.join()
threading.settrace(None)
if errors:
    print("\n".join(errors))
elif not reached:
    print("skip: the threads did not reach the order (importlib changed?)")
else:
    print("ok")
"""


def test_a_lazy_name_survives_a_false_deadlock_in_importlib() -> None:
    done = subprocess.run(
        [sys.executable, "-c", _FALSE_DEADLOCK],
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, "STARIO_TRACER": "noop"},
    )
    output = done.stdout + done.stderr
    if done.stdout.startswith("skip:"):
        pytest.skip(done.stdout.strip())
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


def _source_root() -> Path:
    """The checkout, for a test that type-checks `src/` with the repo config.

    The wheel builds run the suite from a copy of the test-sources only (and
    so does one CI job): there is no `src/` there to check."""
    root = Path(__file__).resolve().parents[1]
    if not (root / "src" / "stario").is_dir():
        pytest.skip("needs the source tree (src/stario)")
    return root


def test_a_misspelt_lazy_name_is_a_type_error(tmp_path: Path) -> None:
    """Type checkers see the names and the submodules, not a `__getattr__`
    that accepts any name (pyrefly, the checker the repo uses)."""
    import shutil

    root = _source_root()
    pyrefly = shutil.which("pyrefly", path=str(Path(sys.executable).parent))
    if pyrefly is None:
        pytest.skip("pyrefly is not installed")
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
    src = _source_root() / "src"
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
