"""The benchmark tools the PGO training runs: settings take effect, no child leaks."""

from __future__ import annotations

import gc
import os
import sys
import time
from pathlib import Path
from typing import Any

import pytest

# -- the benchmark tools -----------------------------------------------------------

ROOT = Path(__file__).resolve().parents[2]


def _load(relative: str, name: str) -> Any:
    import importlib.util

    sys.path.insert(0, str(ROOT / "benchmarks" / "client"))
    try:
        spec = importlib.util.spec_from_file_location(name, ROOT / relative)
        assert spec is not None
        assert spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.pop(0)


def test_pgo_training_can_change_the_calls_per_case() -> None:
    inproc = _load("benchmarks/client/inproc.py", "_test_inproc")
    inproc.N = 600
    assert inproc.calls(1.0) == 600
    assert inproc.calls(0.25) == 150
    inproc.N = 40
    assert inproc.calls(0.5) == 20


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="bench.py reads peak memory with the POSIX resource module, and the "
    "test probes the child with os.kill(pid, 0); the PGO training that runs "
    "these tools is GCC only",
)
def test_a_server_that_never_answers_is_stopped(tmp_path: Path) -> None:
    bench = _load("benchmarks/client/bench.py", "_test_bench")
    pid_file = tmp_path / "pid"
    script = tmp_path / "silent.py"
    script.write_text(
        f"import os, time\nopen({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
        "time.sleep(600)\n"
    )
    with _no_resource_warning():
        with pytest.raises(RuntimeError, match="not ready"):
            bench.start_server(None, tmp_path / "log", script=script, ready_timeout=1.5)
        gc.collect()
    pid = int(pid_file.read_text())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    os.kill(pid, 9)
    pytest.fail("the server child was left running")


class _no_resource_warning:
    def __enter__(self):
        import warnings

        self._catch = warnings.catch_warnings(record=True)
        self._seen = self._catch.__enter__()
        warnings.simplefilter("always", ResourceWarning)
        return self

    def __exit__(self, *exc):
        self._catch.__exit__(*exc)
        leaks = [w for w in self._seen if issubclass(w.category, ResourceWarning)]
        assert not leaks, [str(w.message) for w in leaks]
        return False
