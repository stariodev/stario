"""Import budgets of docs/client-design.md, section 8, each in a fresh process.

1. `import stario` loads nothing else (not even `asyncio`). What a server
   imports does not load the client, and its memory stays under a ceiling.
2. The client alone does not load the server, and its memory stays under a
   ceiling over `import asyncio`.

The module sets are checked in a process that imported nothing first. The
memory is measured over a process that has imported `asyncio` and the
helpers below, twice, each time in a new interpreter:

- resident memory (RSS), what the process costs the host (not on Windows);
- the Python allocations under `tracemalloc`, which do not depend on the
  platform's page size or allocator.

A first run of each entry writes the `.pyc` files, so compiling is not
measured (an installed wheel has them).

The rule for the ceilings: the module sets are strict everywhere. Tight
memory ceilings apply only where they were measured, keyed on platform,
machine, implementation, the full Python version and the build: the numbers
of 9 December 2026 plus 0.25 MB traced (one more module of about 0.3 MB
fails) and 0.8 MB RSS (a loaded machine). The standard library's cost moves
between patch releases and platforms, so anywhere else only the traced
ceiling applies, and it is wide: it catches the server or the client being
loaded whole. RSS is not compared there: it also counts how the interpreter
build's own pages are touched (Python 3.13.18 read 4.4 MB for the server on
aarch64 Linux and 11.9 MB on x86_64 Linux, both with 2.5 MB traced and the
same modules).
`STARIO_PRINT_MEMORY=1` prints what each entry measured.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

MB = 1024 * 1024
FREE_THREADED = not sys._is_gil_enabled()

_CHILD = r"""
import gc, json, os, subprocess, sys
import asyncio

def rss():
    if sys.platform.startswith("linux"):
        with open("/proc/self/statm") as f:
            return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    if sys.platform == "darwin":
        out = subprocess.check_output(["ps", "-o", "rss=", "-p", str(os.getpid())])
        return int(out) * 1024
    return None

TRACE = sys.argv[1] == "trace"
if TRACE:
    import tracemalloc
gc.collect()
modules = set(sys.modules)
if TRACE:
    tracemalloc.start()
else:
    before = rss()
exec(compile(sys.argv[2], "<entry>", "exec"))
gc.collect()
if TRACE:
    used = tracemalloc.get_traced_memory()[0]
else:
    after = rss()
    used = None if before is None else after - before
print(json.dumps({"used": used, "new": sorted(set(sys.modules) - modules)}))
"""

# What a server imports: the names of a handler file, an App with a route.
SERVER = """
from stario import App, Context, Route, Span, Writer, h, serve

async def home(c: Context, w: Writer) -> None:
    w.html(h.P("hi"))

async def main():
    app = App()
    app.add(Route("GET /"), home)

asyncio.run(main())
"""

CLIENT = "from stario import Client, Transport"

# The server's modules, none of which the client may load.
SERVER_MODULES = (
    "importlib.metadata",
    "stario._json_schema",
    "stario.cookies",
    "stario.datastar",
    "stario.filesystem",
    "stario.http.app",
    "stario.http.config",
    "stario.http.context",
    "stario.http.dispatch",
    "stario.http.invoke",
    "stario.http.route",
    "stario.http.server",
    "stario.http.writer",
    "stario.markup",
    "stario.telemetry",
    "stario_cython.markup",
    "stario_cython.protocol",
)
CLIENT_MODULES = ("stario.http.client", "stario_cython.client")


def _env() -> dict[str, str]:
    env = {**os.environ, "STARIO_TRACER": "noop"}
    env.pop("PYTHONDONTWRITEBYTECODE", None)  # the warm-up writes the .pyc
    return env


def _run(mode: str, entry: str) -> dict:
    done = subprocess.run(
        [sys.executable, "-c", _CHILD, mode, entry],
        capture_output=True,
        text=True,
        timeout=120,
        env=_env(),
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


def _measure(
    name: str, entry: str, rounds: int = 3
) -> tuple[float | None, float, list[str]]:
    """(RSS in MB, median of `rounds`; traced MB; modules the entry loaded)."""
    _run("rss", entry)  # warm-up: compiles and writes the .pyc files
    runs = [_run("rss", entry) for _ in range(rounds)]
    traced = _run("trace", entry)
    used = sorted(r["used"] for r in runs if r["used"] is not None)
    rss = used[len(used) // 2] / MB if used else None
    if os.environ.get("STARIO_PRINT_MEMORY"):
        shown = "n/a" if rss is None else f"{rss:.2f}"
        print(
            f"\n{name}: RSS +{shown} MB, traced +{traced['used'] / MB:.2f} MB, "
            f"{len(traced['new'])} modules"
        )
    return rss, traced["used"] / MB, traced["new"]


# Measured MB over `asyncio` (RSS, traced), keyed on where it was measured:
# (sys.platform, machine, implementation, version, free-threaded).
MEASURED = {
    ("darwin", "arm64", "cpython", "3.14.0", False): {
        "stario": (0.75, 0.47),
        "server": (4.85, 3.13),
        "client": (4.08, 2.54),
    },
    ("darwin", "arm64", "cpython", "3.14.0", True): {
        "stario": (0.55, 0.54),
        "server": (6.25, 4.69),
        # On a free-threaded build the interpreter keeps one table of all
        # code constants, which doubles as it fills: from stage 5 (3.20) to
        # the audit the client's own code grew by 0.08 MB, crossed a
        # doubling, and read 4.20. `uuid` and `email.utils` are no longer
        # loaded with the client, which keeps it below that step.
        "client": (4.94, 3.08),
    },
    ("darwin", "arm64", "cpython", "3.13.6", False): {
        "stario": (0.05, 0.01),
        "server": (4.30, 2.52),
        "client": (3.73, 2.09),
    },
}
RSS_MARGIN, TRACED_MARGIN = 0.8, 0.25
# Traced MB anywhere else: below a whole server (5.7 traced before stage 5)
# or a client with the server in it (6.8), with room for any platform.
WIDE = {"stario": 1.5, "server": 6.5, "client": 5.0}


def _where() -> tuple[str, str, str, str, bool]:
    import platform

    return (
        sys.platform,
        platform.machine(),
        sys.implementation.name,
        platform.python_version(),
        FREE_THREADED,
    )


def _ceiling(entry: str) -> tuple[float | None, float]:
    """(RSS ceiling, None where not measured; traced ceiling) in MB."""
    measured = MEASURED.get(_where())
    if measured is None:
        return None, WIDE[entry]
    rss, traced = measured[entry]
    return rss + RSS_MARGIN, traced + TRACED_MARGIN


def _check_entry(entry: str, rss: float | None, traced: float) -> None:
    rss_ceiling, traced_ceiling = _ceiling(entry)
    if rss is not None and rss_ceiling is not None:
        assert rss <= rss_ceiling, f"{entry}: RSS {rss:.2f} MB > {rss_ceiling:.2f}"
    assert traced <= traced_ceiling, (
        f"{entry}: traced {traced:.2f} MB > {traced_ceiling:.2f}"
    )


def _modules_after(entry: str) -> set[str]:
    """The modules loaded by `entry` in a process that imported nothing first."""
    code = f"import sys\n{entry}\nprint(repr(sorted(sys.modules)))"
    done = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=60,
        env=_env(),
    )
    assert done.returncode == 0, done.stderr
    return set(eval(done.stdout.strip().splitlines()[-1]))


# Heavy standard modules none of the three entries may load: `importlib.metadata`
# (3.5 MB), `sysconfig`; `pathlib` and `hashlib` only through a server feature.
NEVER = ("importlib.metadata", "sysconfig")


def test_import_stario_loads_nothing_else() -> None:
    loaded = _modules_after("import stario")
    assert sorted(m for m in loaded if m.startswith("stario")) == ["stario"]
    for module in ("asyncio", "pathlib", "typing", *NEVER):
        assert module not in loaded, module
    rss, traced, _ = _measure("import stario", "import stario")
    # Before stage 5: 7.3 MB RSS over asyncio, any Stario import.
    _check_entry("stario", rss, traced)


def test_a_server_does_not_load_the_client() -> None:
    loaded = _modules_after(
        SERVER.replace("asyncio.run", "import asyncio\nasyncio.run")
    )
    assert not [m for m in loaded if m.startswith(CLIENT_MODULES)]
    assert "importlib.metadata" not in loaded
    assert "sysconfig" not in loaded
    rss, traced, new = _measure("server", SERVER)
    assert not [m for m in new if m.startswith(CLIENT_MODULES)], new
    # Before stage 5: 7.4 MB RSS and 5.7 MB traced (3.14t: 9.7 and 7.3).
    _check_entry("server", rss, traced)


def test_the_client_does_not_load_the_server() -> None:
    loaded = _modules_after(CLIENT)
    assert not [m for m in loaded if m.startswith(SERVER_MODULES)]
    # Python 3.15's own stdlib imports pathlib when loading asyncio/ssl.
    forbidden = (
        ("hashlib", *NEVER)
        if sys.version_info >= (3, 15)
        else ("pathlib", "hashlib", *NEVER)
    )
    for module in forbidden:
        assert module not in loaded, module
    rss, traced, new = _measure("client", CLIENT)
    assert not [m for m in new if m.startswith(SERVER_MODULES)], new
    # Before stage 5: 9.8 MB RSS and 6.8 MB traced, the whole server included.
    _check_entry("client", rss, traced)


@pytest.mark.parametrize("name", ["App", "Client", "h", "serve", "__version__"])
def test_a_root_name_resolves_once_and_is_cached(name: str) -> None:
    import stario

    value = getattr(stario, name)
    assert vars(stario)[name] is value
    assert name in dir(stario)
