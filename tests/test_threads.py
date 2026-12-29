"""Worker-thread runtime: shutdown fan-out, leader-loop mirroring, STARIO_THREADS."""

import asyncio
import gc
import json
import os
import queue
import socket
import sys
import tempfile
import threading
from collections.abc import Callable, Coroutine
from io import StringIO
from typing import Any, ClassVar

import pytest

from stario import App, Route
from stario.exceptions import StarioError
from stario.http.config import ServerConfig
from stario.http.server import (
    Server,
    _same_loop_factory,
    gil_is_enabled,
    loop_implementation,
    require_thread_workers,
    reuseport_supported,
)
from stario.telemetry.json import JsonTracer
from tests.test_server import _read_http_response, _serve


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def _connect_tcp(
    host: str, port: int
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    async with asyncio.timeout(2.0):
        while True:
            try:
                return await asyncio.open_connection(host, port)
            except OSError:
                await asyncio.sleep(0.005)


def _run_server(
    server: Server,
    runner: Callable[[Coroutine[Any, Any, None]], Any] = asyncio.run,
) -> tuple[threading.Thread, list[BaseException]]:
    """Serve on a fresh thread whose leader loop comes from `runner`."""
    errors: list[BaseException] = []

    def body() -> None:
        try:
            with server.tracer:
                runner(server.serve())
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=body, name="stario-main")
    thread.start()
    return thread, errors


@pytest.fixture
def short_socket_path():
    """AF_UNIX paths are limited to ~104 bytes on macOS; pytest's tmp_path is too long."""
    if not hasattr(socket, "AF_UNIX"):
        pytest.skip("no Unix domain sockets on this platform")
    path = os.path.join(
        tempfile.gettempdir(), f"stario-thr-{os.getpid()}-{os.urandom(3).hex()}.sock"
    )
    yield path
    if os.path.exists(path):
        os.unlink(path)


def test_require_thread_workers_allows_one() -> None:
    require_thread_workers(1)


def test_require_thread_workers_rejects_gil(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("STARIO_THREADS_ALLOW_GIL", raising=False)
    if not gil_is_enabled():
        pytest.skip("GIL is already disabled")
    with pytest.raises(StarioError, match="STARIO_THREADS>1"):
        require_thread_workers(2)


def test_require_thread_workers_allow_gil_hatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("STARIO_THREADS_ALLOW_GIL", "1")
    require_thread_workers(4)


def test_require_thread_workers_gil_reenabled(monkeypatch: pytest.MonkeyPatch) -> None:
    import sysconfig

    monkeypatch.delenv("STARIO_THREADS_ALLOW_GIL", raising=False)
    monkeypatch.setattr("stario.http.server.gil_is_enabled", lambda: True)
    monkeypatch.setattr(
        sysconfig,
        "get_config_var",
        lambda name: 1 if name == "Py_GIL_DISABLED" else None,
    )
    with pytest.raises(StarioError, match="GIL to stay disabled"):
        require_thread_workers(2)


async def test_signal_shutdown_completes_other_loop() -> None:
    app = App()
    started = threading.Event()
    results: queue.Queue[object] = queue.Queue()

    def run_other() -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        async def wait_shutdown() -> None:
            app.attach_loop()
            started.set()
            await app.shutdown

        try:
            loop.run_until_complete(wait_shutdown())
            results.put("ok")
        except BaseException as exc:
            results.put(exc)
        finally:
            loop.close()

    thread = threading.Thread(target=run_other)
    thread.start()
    assert started.wait(timeout=2.0)
    app.signal_shutdown()
    thread.join(timeout=2.0)
    assert results.get(timeout=1.0) == "ok"
    assert app.shutting_down


def test_loop_implementation_classifies_running_loop() -> None:
    seen: list[str] = []

    async def probe() -> None:
        seen.append(loop_implementation())

    asyncio.run(probe(), loop_factory=asyncio.SelectorEventLoop)
    assert seen == ["asyncio"]


def test_reuseport_supported_on_tcp() -> None:
    if sys.platform == "win32":
        pytest.skip("SO_REUSEPORT is not available on Windows")
    assert reuseport_supported(unix=False) is True


def test_unix_reuseport_probe_does_not_raise() -> None:
    supported = reuseport_supported(unix=True)
    assert supported in (True, False)


@pytest.mark.asyncio
async def test_unix_threads_fall_back_to_one(
    monkeypatch: pytest.MonkeyPatch, short_socket_path: str
) -> None:
    monkeypatch.setenv("STARIO_THREADS_ALLOW_GIL", "1")
    monkeypatch.setattr(
        "stario.http.server.reuseport_supported", lambda **_kwargs: False
    )
    output = StringIO()
    apps: list[App] = []

    async def serve_bootstrap(app: App, span: Any):
        apps.append(app)

        async def hello(_c: Any, w: Any) -> None:
            w.text("one-thread")

        app.add(Route("GET", "/"), hello)
        yield

    server = Server(
        serve_bootstrap,
        JsonTracer(output),
        config=ServerConfig(
            unix_socket=short_socket_path,
            graceful_shutdown_timeout=0.5,
            threads=4,
        ),
    )

    with pytest.raises(StarioError, match="requires SO_REUSEPORT"):
        await _serve(server)


@pytest.mark.asyncio
async def test_threaded_workers_mirror_asyncio_leader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An asyncio leader produces asyncio worker threads."""
    if not reuseport_supported(unix=False):
        pytest.skip("SO_REUSEPORT is required for STARIO_THREADS>1")
    monkeypatch.setenv("STARIO_THREADS_ALLOW_GIL", "1")
    kinds: list[str] = []
    modules: list[str] = []
    apps: list[App] = []
    port = _free_tcp_port()

    async def serve_bootstrap(app: App, span: Any):
        apps.append(app)

        async def hello(_c: Any, w: Any) -> None:
            kinds.append(loop_implementation())
            modules.append(type(asyncio.get_running_loop()).__module__)
            w.text("hello-threads")

        app.add(Route("GET", "/"), hello)
        yield

    server = Server(
        serve_bootstrap,
        JsonTracer(StringIO()),
        config=ServerConfig(
            host="127.0.0.1",
            port=port,
            graceful_shutdown_timeout=0.5,
            threads=2,
        ),
    )

    thread, errors = _run_server(server)
    try:
        reader, writer = await _connect_tcp("127.0.0.1", port)
        writer.write(b"GET / HTTP/1.1\r\nHost: t\r\n\r\n")
        await writer.drain()
        status, body = await _read_http_response(reader)
        writer.close()
        assert status == 200
        assert body == b"hello-threads"
        assert kinds == ["asyncio"]
        assert modules
        assert all(not module.startswith("uvloop") for module in modules)
    finally:
        if apps:
            apps[0].signal_shutdown()
        thread.join(5.0)
        assert errors == []


class _ThirdPartyLoop(asyncio.SelectorEventLoop):
    """Stands in for a loop that is neither stdlib asyncio nor uvloop (loopyloop, rloop)."""

    threads: ClassVar[list[str]] = []

    def __init__(self) -> None:
        super().__init__()
        _ThirdPartyLoop.threads.append(threading.current_thread().name)


@pytest.mark.asyncio
async def test_threaded_workers_mirror_third_party_leader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A third-party leader loop produces worker threads of the same class."""
    if not reuseport_supported(unix=False):
        pytest.skip("SO_REUSEPORT is required for STARIO_THREADS>1")
    monkeypatch.setenv("STARIO_THREADS_ALLOW_GIL", "1")
    monkeypatch.setattr(_ThirdPartyLoop, "threads", [])
    loop_classes: list[type] = []
    apps: list[App] = []
    port = _free_tcp_port()

    async def serve_bootstrap(app: App, span: Any):
        apps.append(app)

        async def hello(_c: Any, w: Any) -> None:
            loop_classes.append(type(asyncio.get_running_loop()))
            w.text("hello-third-party")

        app.add(Route("GET", "/"), hello)
        yield

    server = Server(
        serve_bootstrap,
        JsonTracer(StringIO()),
        config=ServerConfig(
            host="127.0.0.1",
            port=port,
            graceful_shutdown_timeout=0.5,
            threads=3,
        ),
    )

    def runner(coro: Coroutine[Any, Any, None]) -> None:
        asyncio.run(coro, loop_factory=_ThirdPartyLoop)

    thread, errors = _run_server(server, runner=runner)
    try:
        reader, writer = await _connect_tcp("127.0.0.1", port)
        writer.write(b"GET / HTTP/1.1\r\nHost: t\r\n\r\n")
        await writer.drain()
        status, body = await _read_http_response(reader)
        writer.close()
        assert status == 200
        assert body == b"hello-third-party"
        assert loop_classes == [_ThirdPartyLoop]
    finally:
        if apps:
            apps[0].signal_shutdown()
        thread.join(5.0)
        assert errors == []
    # The leader plus both extra workers built one each.
    assert sorted(_ThirdPartyLoop.threads[1:]) == ["stario-worker-1", "stario-worker-2"]


def test_worker_loop_needing_arguments_fails_clearly() -> None:
    """A loop class that can't be built without arguments names itself."""

    class NeedsArgs(asyncio.SelectorEventLoop):
        _closed = True

        def __init__(self, required: int) -> None:
            super().__init__()

    loop = NeedsArgs(1)
    try:
        factory = _same_loop_factory(loop)
        with pytest.raises(StarioError, match="NeedsArgs"):
            factory()
    finally:
        loop.close()


@pytest.mark.asyncio
async def test_threaded_serve_records_thread_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not reuseport_supported(unix=False):
        pytest.skip("SO_REUSEPORT is required for STARIO_THREADS>1")
    monkeypatch.setenv("STARIO_THREADS_ALLOW_GIL", "1")
    output = StringIO()
    apps: list[App] = []
    port = _free_tcp_port()

    async def serve_bootstrap(app: App, span: Any):
        apps.append(app)

        async def hello(_c: Any, w: Any) -> None:
            w.text("ok")

        app.add(Route("GET", "/"), hello)
        yield

    server = Server(
        serve_bootstrap,
        JsonTracer(output),
        config=ServerConfig(
            host="127.0.0.1",
            port=port,
            graceful_shutdown_timeout=0.5,
            threads=2,
        ),
    )

    thread, errors = _run_server(server)
    try:
        reader, writer = await _connect_tcp("127.0.0.1", port)
        writer.write(b"GET / HTTP/1.1\r\nHost: t\r\n\r\n")
        await writer.drain()
        await _read_http_response(reader)
        writer.close()
    finally:
        if apps:
            apps[0].signal_shutdown()
        thread.join(5.0)
        assert errors == []

    spans = [json.loads(line) for line in output.getvalue().splitlines()]
    startup = next(s for s in spans if s["name"] == "server.startup")
    assert startup["attributes"]["server.threads"] == 2
    assert "server.threads_requested" not in startup["attributes"]
    assert startup["attributes"]["server.event_loop"] == "asyncio"
    assert startup["attributes"]["server.worker_event_loop"] == "asyncio"
    assert "server.listen_balance" not in startup["attributes"]


@pytest.mark.asyncio
async def test_threaded_workers_mirror_uvloop_leader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A uvloop leader produces uvloop worker threads."""
    uvloop = pytest.importorskip("uvloop")
    if not reuseport_supported(unix=False):
        pytest.skip("SO_REUSEPORT is required for STARIO_THREADS>1")
    monkeypatch.setenv("STARIO_THREADS_ALLOW_GIL", "1")
    output = StringIO()
    loop_modules: list[str] = []
    kinds: list[str] = []
    apps: list[App] = []
    port = _free_tcp_port()

    async def serve_bootstrap(app: App, span: Any):
        apps.append(app)

        async def hello(_c: Any, w: Any) -> None:
            loop_modules.append(type(asyncio.get_running_loop()).__module__)
            kinds.append(loop_implementation())
            w.text("hello-uvloop")

        app.add(Route("GET", "/"), hello)
        yield

    server = Server(
        serve_bootstrap,
        JsonTracer(output),
        config=ServerConfig(
            host="127.0.0.1",
            port=port,
            graceful_shutdown_timeout=0.5,
            threads=2,
        ),
    )

    thread, errors = _run_server(server, runner=uvloop.run)
    try:
        reader, writer = await _connect_tcp("127.0.0.1", port)
        writer.write(b"GET / HTTP/1.1\r\nHost: t\r\n\r\n")
        await writer.drain()
        status, body = await _read_http_response(reader)
        writer.close()
        assert status == 200
        assert body == b"hello-uvloop"
        assert loop_modules
        assert all(module.startswith("uvloop") for module in loop_modules)
        assert kinds == ["uvloop"]
    finally:
        if apps:
            apps[0].signal_shutdown()
        thread.join(5.0)
        assert errors == []

    spans = [json.loads(line) for line in output.getvalue().splitlines()]
    startup = next(s for s in spans if s["name"] == "server.startup")
    assert startup["attributes"]["server.event_loop"] == "uvloop"
    assert startup["attributes"]["server.worker_event_loop"] == "uvloop"


@pytest.mark.asyncio
async def test_threaded_serve_tcp(monkeypatch: pytest.MonkeyPatch) -> None:
    if not reuseport_supported(unix=False):
        pytest.skip("SO_REUSEPORT is required for STARIO_THREADS>1")
    monkeypatch.setenv("STARIO_THREADS_ALLOW_GIL", "1")
    port = _free_tcp_port()
    apps: list[App] = []

    async def serve_bootstrap(app: App, span: Any):
        apps.append(app)

        async def hello(_c: Any, w: Any) -> None:
            w.text("hello-tcp")

        app.add(Route("GET", "/"), hello)
        yield

    server = Server(
        serve_bootstrap,
        JsonTracer(StringIO()),
        config=ServerConfig(
            host="127.0.0.1",
            port=port,
            graceful_shutdown_timeout=0.5,
            threads=2,
        ),
    )

    run_task = asyncio.create_task(_serve(server))
    try:
        reader, writer = await _connect_tcp("127.0.0.1", port)
        writer.write(b"GET / HTTP/1.1\r\nHost: t\r\n\r\n")
        await writer.drain()
        status, body = await _read_http_response(reader)
        writer.close()
        assert status == 200
        assert body == b"hello-tcp"
        gc.collect()
        reader, writer = await _connect_tcp("127.0.0.1", port)
        writer.write(b"GET / HTTP/1.1\r\nHost: t\r\n\r\n")
        await writer.drain()
        status, body = await _read_http_response(reader)
        writer.close()
        assert status == 200
        assert body == b"hello-tcp"
    finally:
        apps[0].signal_shutdown()
        async with asyncio.timeout(5.0):
            await run_task


def test_pin_worker_cpu_wraps_over_the_allowed_set(monkeypatch) -> None:
    from stario.http import server as server_mod

    pinned: list[set[int]] = []
    monkeypatch.setattr(
        os,
        "sched_setaffinity",
        lambda pid, cpus: pinned.append(set(cpus)),
        raising=False,
    )
    allowed = [2, 5, 7]
    assert server_mod.pin_worker_cpu(0, allowed) == 2
    assert server_mod.pin_worker_cpu(1, allowed) == 5
    assert server_mod.pin_worker_cpu(3, allowed) == 2
    assert pinned == [{2}, {5}, {2}]
    # Nothing to pin to: a no-op, never an error.
    assert server_mod.pin_worker_cpu(0, []) is None


def test_pin_worker_cpu_is_a_no_op_without_sched_setaffinity(monkeypatch) -> None:
    from stario.http import server as server_mod

    monkeypatch.delattr(os, "sched_setaffinity", raising=False)
    assert server_mod.pin_worker_cpu(0, [0, 1]) is None


def test_pin_threads_config_from_env(monkeypatch) -> None:
    assert ServerConfig().pin_threads is False
    monkeypatch.setenv("STARIO_PIN_THREADS", "1")
    assert ServerConfig.from_env().pin_threads is True


@pytest.mark.asyncio
async def test_threaded_shutdown_names_tasks_from_every_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Workers drain on their own loops; thread 0 records their cancels."""
    if not reuseport_supported(unix=False):
        pytest.skip("SO_REUSEPORT is required for STARIO_THREADS>1")
    monkeypatch.setenv("STARIO_THREADS_ALLOW_GIL", "1")
    output = StringIO()
    apps: list[App] = []
    port = _free_tcp_port()
    requests = 6

    async def deaf_loop() -> None:
        while True:
            await asyncio.sleep(3600)

    async def serve_bootstrap(app: App, span: Any):
        apps.append(app)

        async def start(_c: Any, w: Any) -> None:
            app.create_task(deaf_loop(), name="deaf")
            w.text("ok")

        app.add(Route("GET", "/"), start)
        yield

    server = Server(
        serve_bootstrap,
        JsonTracer(output),
        config=ServerConfig(
            host="127.0.0.1",
            port=port,
            graceful_shutdown_timeout=0.05,
            threads=2,
        ),
    )

    thread, errors = _run_server(server)
    try:
        for _ in range(requests):
            reader, writer = await _connect_tcp("127.0.0.1", port)
            writer.write(b"GET / HTTP/1.1\r\nHost: t\r\nConnection: close\r\n\r\n")
            await writer.drain()
            await _read_http_response(reader)
            writer.close()
    finally:
        if apps:
            apps[0].signal_shutdown()
        thread.join(5.0)
        assert errors == []

    spans = [json.loads(line) for line in output.getvalue().splitlines()]
    shutdown = next(s for s in spans if s["name"] == "server.shutdown")
    events = [
        e for e in shutdown["events"] if e["name"] == "server.shutdown.task_cancelled"
    ]
    assert shutdown["attributes"]["server.shutdown.cancelled_tasks"] == requests
    assert len(events) == requests
    assert {e["attributes"]["task.name"] for e in events} == {"deaf"}
    workers = [e for e in events if "server.thread" in e["attributes"]]
    assert all(e["attributes"]["server.thread"] == 1 for e in workers)


@pytest.mark.parametrize(
    ("module", "expected"),
    [
        ("asyncio", "asyncio"),
        ("asyncio.unix_events", "asyncio"),
        ("ringloop", "ringloop"),
        ("ringloop.loop", "ringloop"),
        ("uvloop", "uvloop"),
        ("uvloop.loop", "uvloop"),
        ("zuvloop._loop", "zuvloop"),
        ("rloop.loop", "rloop"),
        ("builtins", "unknown"),
    ],
)
def test_loop_implementation_reports_package_name(module: str, expected: str) -> None:
    FakeLoop = type("FakeLoop", (), {"__module__": module})
    assert loop_implementation(FakeLoop()) == expected  # type: ignore[arg-type]


def test_loop_implementation_walks_mro_past_main_subclass() -> None:
    BaseLoop = type("BaseLoop", (), {"__module__": "ringloop.loop"})
    SubLoop = type("SubLoop", (BaseLoop,), {"__module__": "__main__"})
    assert loop_implementation(SubLoop()) == "ringloop"  # type: ignore[arg-type]


def test_same_loop_factory_preserves_ringloop_backend() -> None:
    seen: list[str | None] = []

    class FakeRingLoop:
        __module__ = "ringloop.loop"

        def __init__(self, backend: str | None = None) -> None:
            self.backend = backend
            seen.append(backend)

    factory = _same_loop_factory(FakeRingLoop(backend="epoll"))  # type: ignore[arg-type]
    created = factory()
    assert created.backend == "epoll"  # type: ignore[attr-defined]
    assert seen == ["epoll", "epoll"]


@pytest.mark.asyncio
async def test_drain_listener_calls_abort_clients() -> None:
    from stario.telemetry.noop import NoOpTracer
    from stario_cython.exchange import Connections

    called: list[str] = []

    class FakeServer:
        def close(self) -> None:
            called.append("close")

        def abort_clients(self) -> None:
            called.append("abort_clients")

        async def wait_closed(self) -> None:
            called.append("wait_closed")

    async def empty_bootstrap(app: App, span: Any):
        yield

    app = App()
    srv = Server(
        empty_bootstrap,
        NoOpTracer(),
        config=ServerConfig(host="127.0.0.1", port=8000, graceful_shutdown_timeout=0.0),
    )
    await srv._drain_listener(FakeServer(), app, Connections())  # type: ignore[arg-type]
    assert called == ["close", "abort_clients", "wait_closed"]


@pytest.mark.asyncio
async def test_create_listener_passes_backlog_for_existing_socket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from stario.telemetry.noop import NoOpTracer
    from stario_cython.exchange import Connections

    captured: list[int | None] = []
    loop = asyncio.get_running_loop()

    async def fake_create_server(*args: Any, **kwargs: Any) -> object:
        captured.append(kwargs.get("backlog"))
        return object()

    monkeypatch.setattr(loop, "create_server", fake_create_server)

    async def empty_bootstrap(app: App, span: Any):
        yield

    srv = Server(
        empty_bootstrap,
        NoOpTracer(),
        config=ServerConfig(host="127.0.0.1", port=8000, backlog=1536),
    )
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        await srv._create_listener(sock, App(), Connections())
    assert captured == [1536]


@pytest.mark.asyncio
async def test_signal_handlers_prefer_loop_and_fall_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import signal

    from stario.telemetry.noop import NoOpTracer

    async def empty_bootstrap(app: App, span: Any):
        yield

    srv = Server(empty_bootstrap, NoOpTracer(), config=ServerConfig(port=8000))
    loop = asyncio.get_running_loop()
    added: list[int] = []
    removed: list[int] = []
    fallback: list[int] = []

    def fake_add(sig: int, _cb: Any) -> None:
        added.append(sig)

    def fake_remove(sig: int) -> None:
        removed.append(sig)

    monkeypatch.setattr(loop, "add_signal_handler", fake_add)
    monkeypatch.setattr(loop, "remove_signal_handler", fake_remove)
    with srv._signal_handlers(App()):
        assert added
    assert removed == added

    def fail_add(_sig: int, _cb: Any) -> None:
        raise NotImplementedError

    monkeypatch.setattr(loop, "add_signal_handler", fail_add)
    monkeypatch.setattr(
        signal, "signal", lambda sig, handler: fallback.append(sig) or handler
    )
    with srv._signal_handlers(App()):
        assert fallback


def test_loop_connections_supports_slots_loop_without_dict() -> None:
    from stario_cython.exchange import (
        Connections,
        bind_loop_connections,
        loop_connections,
    )

    class SlotsLoop:
        __slots__ = ("__weakref__",)

    loop = SlotsLoop()
    conns = Connections()
    assert bind_loop_connections(loop, conns) is conns  # type: ignore[arg-type]
    assert loop_connections(loop) is conns  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_threaded_shutdown_records_stuck_workers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A worker thread still alive after join_timeout is recorded on shutdown span."""
    if not reuseport_supported(unix=False):
        pytest.skip("SO_REUSEPORT is required for STARIO_THREADS>1")
    monkeypatch.setenv("STARIO_THREADS_ALLOW_GIL", "1")
    output = StringIO()
    apps: list[App] = []
    release = threading.Event()
    port = _free_tcp_port()

    async def serve_bootstrap(app: App, span: Any):
        apps.append(app)

        async def hello(_c: Any, w: Any) -> None:
            w.text("ok")

        app.add(Route("GET", "/"), hello)
        yield

    server = Server(
        serve_bootstrap,
        JsonTracer(output),
        config=ServerConfig(
            host="127.0.0.1",
            port=port,
            graceful_shutdown_timeout=0.0,
            threads=2,
        ),
    )

    real_run_worker = server.run_reuseport_worker
    blocked_threads: list[threading.Thread] = []

    async def stuck_worker(worker: Any) -> None:
        blocked_threads.append(worker.thread)
        await real_run_worker(worker)
        release.wait(timeout=5.0)

    monkeypatch.setattr(server, "run_reuseport_worker", stuck_worker)
    monkeypatch.setattr(
        "stario.http.server._LoopWorker.join",
        lambda self, timeout=None: None,
    )

    thread, errors = _run_server(server)
    try:
        reader, writer = await _connect_tcp("127.0.0.1", port)
        writer.write(b"GET / HTTP/1.1\r\nHost: t\r\nConnection: close\r\n\r\n")
        await writer.drain()
        await _read_http_response(reader)
        writer.close()
        apps[0].signal_shutdown()
        thread.join(5.0)
        assert errors == []
    finally:
        release.set()
        for t in blocked_threads:
            t.join(5.0)

    spans = [json.loads(line) for line in output.getvalue().splitlines()]
    shutdown = next(s for s in spans if s["name"] == "server.shutdown")
    assert shutdown["attributes"]["server.shutdown.stuck_workers"] == 1


@pytest.mark.skipif(gil_is_enabled(), reason="requires free-threaded Python")
def test_server_hotpath_shared_objects_are_immortal() -> None:
    from stario.http.context import _NO_PARAMS, EMPTY_MATCH
    from stario.http.middleware import _FETCH_SAFE_METHODS
    from stario_cython.exchange import (
        content_type_is_compressible,
        http_date,
        negotiate_content_encoding,
    )
    from stario_cython.markup import (
        remember_attrs,
        render_bytes,
        splice_attribute,
        splice_child,
    )

    for obj in (
        EMPTY_MATCH,
        _NO_PARAMS,
        _FETCH_SAFE_METHODS,
        render_bytes,
        splice_child,
        splice_attribute,
        remember_attrs,
        negotiate_content_encoding,
        content_type_is_compressible,
        http_date,
    ):
        assert sys._is_immortal(obj), f"expected immortal: {obj!r}"
