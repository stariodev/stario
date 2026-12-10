"""Free threading: one `Client` shared by N event loops in N threads (stage 4).

docs/client-design.md, section 7, "Proof". Skipped unless the interpreter is
free-threaded and the GIL is really off: with the GIL the loops take turns,
and these tests would only prove the single-loop case again.

Every test runs the loops at once in their own threads (`run_loops`) and
checks, per loop, that no task outlives its work and that nothing stays on
the loop's tick once the loop has ended; and, for the process, that no file
descriptor stays open (`no_fd_leaks`).
"""

from __future__ import annotations

import asyncio
import gc
import importlib.util
import os
import ssl
import subprocess
import sys
import sysconfig
import threading
import time
import tracemalloc
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from io import StringIO
from pathlib import Path
from typing import Any

import pytest

from stario import App, Route
from stario.http.client import Client, ClientError, Transport, tls_context
from stario.http.compression import CompressionConfig
from stario.http.config import ServerConfig
from stario.http.server import Server, gil_is_enabled, reuseport_supported
from stario.http.sharing import mark_bootstrap, unmark_bootstrap
from stario.telemetry.json import JsonTracer
from stario_cython.protocol import Connections, loop_connections
from tests.client.net import Certs, free_port, make_certs, open_fds, serve_app

FREE = bool(sysconfig.get_config_var("Py_GIL_DISABLED")) and not gil_is_enabled()
pytestmark = pytest.mark.skipif(
    not FREE, reason="needs a free-threaded build with the GIL off"
)

LOOPS = 4
ROOT = Path(__file__).resolve().parent.parent


def _immortal(obj: object) -> bool:
    return bool(sys._is_immortal(obj))  # type: ignore[attr-defined]


# -- the origin: a Stario app on loopback, on a loop and thread of its own ------


def origin_app(arrived: threading.Event | None = None, slow_target: int = 0) -> App:
    app = App()
    seen = [0]

    async def echo(c: Any, w: Any) -> None:
        tag = c.req.query.get("tag") or ""
        w.headers.set("x-tag", tag)
        w.text(tag)

    async def big(c: Any, w: Any) -> None:
        tag = c.req.query.get("tag") or ""
        w.text((tag + " ") * 4000)  # compressible, about 40-60 KB

    async def cookie(c: Any, w: Any) -> None:
        name = c.req.query.get("name") or "n"
        value = c.req.query.get("value") or ""
        w.headers.add("set-cookie", f"{name}={value}; Path=/")
        w.text(c.req.headers.get("cookie") or "")

    async def slow(c: Any, w: Any) -> None:
        seen[0] += 1
        if arrived is not None and seen[0] >= slow_target:
            arrived.set()
        await asyncio.sleep(60)
        w.text("late")

    app.add(Route("GET", "/echo"), echo)
    app.add(Route("GET", "/big"), big)
    app.add(Route("GET", "/cookie"), cookie)
    app.add(Route("GET", "/slow"), slow)
    return app


class Origin:
    """`origin_app` served by `serve_app` on an event loop in its own thread."""

    def __init__(
        self,
        tls: Any = None,
        *,
        arrived: threading.Event | None = None,
        slow_target: int = 0,
    ) -> None:
        self.tls = tls
        self.arrived = arrived
        self.slow_target = slow_target
        self.port = 0
        self._ready = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop: asyncio.Future[None] | None = None
        self._error: BaseException | None = None
        self._thread = threading.Thread(target=self._run, name="origin")

    def _run(self) -> None:
        async def main() -> None:
            self._loop = asyncio.get_running_loop()
            self._stop = self._loop.create_future()
            app = origin_app(self.arrived, self.slow_target)
            compression = CompressionConfig(min_size=256)
            async with serve_app(app, tls=self.tls, compression=compression) as served:
                self.port = served.port
                self._ready.set()
                await self._stop

        try:
            asyncio.run(main())
        except (
            BaseException
        ) as exc:  # pragma: no cover - reported by __enter__/__exit__
            self._error = exc
            self._ready.set()

    @property
    def base(self) -> str:
        return f"{'https' if self.tls else 'http'}://127.0.0.1:{self.port}"

    def __enter__(self) -> Origin:
        self._thread.start()
        assert self._ready.wait(10), "the origin did not start"
        if self._error is not None:
            raise self._error
        return self

    def __exit__(self, *exc: object) -> None:
        loop, stop = self._loop, self._stop
        assert loop is not None
        assert stop is not None
        loop.call_soon_threadsafe(lambda: stop.done() or stop.set_result(None))
        self._thread.join(10)
        assert not self._thread.is_alive(), "the origin did not stop"


# -- running loops in threads -------------------------------------------------


def run_loops(
    n: int,
    work: Callable[[int], Awaitable[Any]],
    *,
    loop_factory: Callable[[], asyncio.AbstractEventLoop] | None = None,
    timeout: float = 60.0,
) -> list[Any]:
    """`work(i)` on loop i, for n loops in n threads started together.

    Raises the first failure. Per loop: no task left when the work ends, and
    nothing on the loop's tick once the loop is closed (its client state
    closes with it). Nothing may hang: every thread ends within `timeout`.
    """
    results: list[Any] = [None] * n
    errors: list[BaseException] = []
    clocks: list[Connections | None] = [None] * n
    start = threading.Barrier(n)

    def body(i: int) -> None:
        async def main() -> Any:
            clocks[i] = loop_connections(asyncio.get_running_loop())
            await asyncio.to_thread(start.wait, 10)
            try:
                return await work(i)
            finally:
                for _ in range(20):
                    await asyncio.sleep(0)
                current = asyncio.current_task()
                left = [
                    t for t in asyncio.all_tasks() if t is not current and not t.done()
                ]
                assert not left, f"loop {i}: tasks left running: {left}"

        try:
            results[i] = asyncio.run(main(), loop_factory=loop_factory)
        except BaseException as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=body, args=(i,), name=f"loop-{i}") for i in range(n)
    ]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + timeout
    for thread in threads:
        thread.join(max(0.0, deadline - time.monotonic()))
    hung = [t.name for t in threads if t.is_alive()]
    assert not hung, f"loops did not finish: {hung}"
    if errors:
        raise errors[0]
    for i, clock in enumerate(clocks):
        assert clock is not None
        assert clock.watched == 0, f"loop {i}: {clock.watched} entries left on its tick"
    return results


async def together(*coros: Awaitable[Any]) -> list[Any]:
    """Run coroutines at once; the first failure cancels the rest."""
    async with asyncio.TaskGroup() as group:
        tasks = [group.create_task(c) for c in coros]  # type: ignore[arg-type]
    return [t.result() for t in tasks]


@contextmanager
def no_fd_leaks() -> Iterator[None]:
    if not os.path.isdir("/dev/fd"):
        # Windows has no /dev/fd: the threads are still checked, the count
        # of open sockets is not.
        yield
        return
    before = open_fds()
    yield
    for _ in range(50):
        gc.collect()
        if not open_fds() - before:
            break
        time.sleep(0.02)
    leaked = open_fds() - before
    assert not leaked, f"file descriptors left open: {sorted(leaked)}"


@pytest.fixture(scope="module")
def certs() -> Iterator[Certs]:
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        yield make_certs(Path(tmp))


def _client(proto: str, tls: Certs | None, **kw: Any) -> Client:
    """A shared client. Plain HTTP/1.1: it makes (and owns) its transport, so
    its `aclose` closes every loop's connections; otherwise the transport is
    passed in, and closing it is its owner's job (`close_all`)."""
    if proto == "h1" and tls is None:
        return Client(shared=True, timeout=20.0, **kw)
    http2 = proto == "h2"
    transport = Transport(
        tls=tls_context(cafile=tls.ca, http2=http2) if tls is not None else None,
        http2=http2,
        cleartext_http2=http2 and tls is None,
        shared=True,
    )
    return Client(transport=transport, shared=True, timeout=20.0, **kw)


async def close_all(client: Client) -> None:
    await client.aclose()
    transport = client.transport
    assert isinstance(transport, Transport)
    await transport.aclose()  # a no-op when the client owned (and closed) it


PROTOCOLS = [
    pytest.param("h1", False, id="h1"),
    pytest.param("h2", False, id="h2"),
    pytest.param("h1", True, id="h1-tls"),
    pytest.param("h2", True, id="h2-tls"),
]


# -- the GIL, and immortal shared objects ----------------------------------------


def test_importing_the_client_keeps_the_gil_off() -> None:
    """The client and everything it imports are free-threading compatible."""
    code = (
        "import sys\n"
        "import stario\n"
        "from stario import Client, Transport\n"
        "import stario.http.client, stario_cython.client, stario_cython.codecs\n"
        "from stario.http.client import AppTransport, CookieJar, tls_context\n"
        "assert not sys._is_gil_enabled(), 'an import turned the GIL back on'\n"
        "print('gil off')\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "gil off"


async def _relay(request: Any) -> Any:  # a middleware's inner send
    return request


def _middleware(send: Any) -> Any:
    async def with_header(request: Any) -> Any:
        request.headers.set("x-mw", "1")
        return await send(request)

    return with_header


def test_a_shared_client_and_what_it_holds_are_immortal() -> None:
    client = Client(
        base_url="https://api.example.com/v1",
        headers={"x-api-key": "secret"},
        params={"v": "2"},
        timeout=12.5,
        cookies=True,
        middleware=[_middleware, _middleware],
        shared=True,
    )
    transport = client.transport
    assert isinstance(transport, Transport)
    assert _immortal(client)
    assert _immortal(transport)
    assert _immortal(client.base_url)
    assert _immortal(client._prefix)
    assert _immortal(client._headers)
    assert all(
        _immortal(pair) and all(map(_immortal, pair)) for pair in client._headers
    )
    assert _immortal(client.params)
    assert _immortal(client.middleware)
    # Every layer of the composed middleware chain, and the closure cell that
    # holds the next one: every loop calls each, and reads each cell.
    layer: Any = client._send
    for _ in range(2):
        assert _immortal(layer)
        (cell,) = layer.__closure__
        assert _immortal(cell)
        layer = cell.cell_contents
    assert layer is transport
    assert _immortal(client.timeout)
    assert _immortal(client.cookies)
    assert _immortal(transport._slot)
    assert _immortal(transport.idle_connection_timeout)
    # Policy is fixed once the client is open.
    with pytest.raises(AttributeError, match="derive"):
        client.timeout = 1.0  # type: ignore[misc]


def test_a_client_is_mortal_unless_several_loops_share_it() -> None:
    plain = Client(base_url="https://api.example.com", timeout=12.5)
    assert not _immortal(plain)
    assert not _immortal(plain.transport)
    assert not _immortal(plain.transport._slot)  # type: ignore[attr-defined]
    assert not _immortal(Client(shared=False))

    async def bootstrap() -> Client:
        # In the bootstrap of a server with several worker loops: shared by default.
        token = mark_bootstrap(LOOPS)
        try:
            return Client(base_url="https://api.example.com", timeout=12.5)
        finally:
            unmark_bootstrap(token)

    opened = asyncio.run(bootstrap())
    assert _immortal(opened)
    assert _immortal(opened.transport)
    # A client derived later (per request) is never made immortal.
    derived = opened.derive(headers={"authorization": "Bearer x"})
    assert not _immortal(derived)
    assert derived.transport is opened.transport


@pytest.mark.parametrize(
    "make",
    [
        lambda: {"blob": bytearray(10_000_000)},  # a mutable cache
        lambda: bytes(10_000_000),  # a large immutable value
        lambda: tuple(range(1_000_000)),  # a long tuple of small ints
    ],
    ids=["dict", "bytes", "tuple"],
)
def test_middleware_state_a_shared_client_holds_stays_free_to_go(make: Any) -> None:
    """A middleware's `nonlocal` state, rebound later, frees the old object.

    A shared client freezes each layer and its closure cells, but what a
    cell holds only when it is the layer below or a small immutable value:
    a cache the middleware resets, or a large value it replaces, must not
    stay in memory forever.
    """
    resets: list[Any] = []

    def caching(send: Any) -> Any:
        state: Any = make()

        async def layer(request: Any) -> Any:
            assert state is not None
            return await send(request)

        def reset() -> None:
            nonlocal state
            state = None

        resets.append(reset)
        return layer

    gc.collect()
    tracemalloc.start()
    try:
        client = Client(middleware=[caching], shared=True)
        held = tracemalloc.get_traced_memory()[0]
        resets[0]()
        gc.collect()
        after = tracemalloc.get_traced_memory()[0]
    finally:
        tracemalloc.stop()
    assert held - after > 7_000_000, (held, after)
    layer: Any = client._send
    assert _immortal(layer)
    assert all(_immortal(cell) for cell in layer.__closure__)
    (send_cell,) = (c for c in layer.__closure__ if c.cell_contents is client.transport)
    assert _immortal(send_cell.cell_contents)


@pytest.mark.parametrize(
    "mode", ["default", "none", "false", "derive", "derive-shared"]
)
def test_clients_made_and_dropped_leave_nothing(mode: str) -> None:
    """A client made per request (any but `shared=True`) is freed whole.

    Measured: the traced memory after many clients come and go, and that no
    object a client holds was made immortal (an immortal object is never
    freed; an interned name per transport was one).
    """
    context = ssl.create_default_context()  # one trust store load, not one each
    # A Python built with OpenSSL's own defaults (the CI runner's 3.14.4)
    # leaves the floor at MINIMUM_SUPPORTED, which the transport refuses.
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    base = Client(base_url="https://api.example.com", cookies=True, shared=False)
    shared_base = Client(base_url="https://api.example.com", cookies=True, shared=True)

    def make() -> Client:
        if mode == "default":
            return Client(base_url="https://api.example.com/v1", timeout=7.0)
        if mode == "derive":
            return base.derive(timeout=5.0, headers={"x-a": "b"})
        if mode == "derive-shared":
            return shared_base.derive(timeout=5.0, params={"q": "1"})
        shared = None if mode == "none" else False
        transport = Transport(tls=context, shared=shared)
        return Client(
            base_url="https://api.example.com/v1",
            headers={"x-a": "b"},
            params={"q": "1"},
            cookies=True,
            timeout=7.0,
            transport=transport,
            shared=shared,
        )

    def check(client: Client) -> None:
        # What the client builds itself (the caller's own constants, an
        # interned literal or the empty tuple, are immortal anyway).
        held = [client, client._headers or None, client.params]
        if mode != "derive-shared":
            transport = client.transport
            held += [transport, transport._slot]  # type: ignore[attr-defined]
        assert not any(_immortal(obj) for obj in held if obj is not None)

    # Enough that a leak of about 100 B per client alone passes the limit.
    count = 600 if mode == "default" else 3000
    for _ in range(100):
        check(make())
    gc.collect()
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        for _ in range(count):
            check(make())
        gc.collect()
        grown = tracemalloc.get_traced_memory()[0] - before
    finally:
        tracemalloc.stop()
    assert grown < count * 16, f"{grown} bytes stayed after {count} clients ({mode})"


def test_the_request_path_reaches_no_shared_mortal_object() -> None:
    """Rule 2: what a request loads on every loop is immortal or a function.

    `benchmarks/client/hotpath.py` records the lines one request runs and
    reads their bytecode for loads of a module attribute, or of a global or
    constant that is not immortal (each a refcount write on a shared object).
    """
    spec = importlib.util.spec_from_file_location(
        "stario_hotpath", ROOT / "benchmarks" / "client" / "hotpath.py"
    )
    assert spec is not None
    assert spec.loader is not None
    hotpath = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hotpath)
    for http2 in (False, True):
        for base_url, shared in ((True, False), (False, False), (True, True)):
            # shared: a shared client with params and middleware, whose own
            # attributes (self.<name>) are checked too.
            found = hotpath.hot_path_findings(
                http2=http2, base_url=base_url, shared=shared
            )
            assert found == {}, found


# -- N loops, one client ---------------------------------------------------------


@pytest.mark.parametrize(("proto", "tls"), PROTOCOLS)
def test_requests_from_every_loop_at_once_stay_in_step(
    proto: str, tls: bool, certs: Certs
) -> None:
    """Every loop sends tagged requests at once; each response is its own."""
    with no_fd_leaks(), Origin(certs.server_context() if tls else None) as origin:
        client = _client(proto, certs if tls else None)
        tasks, rounds = 12, 15
        stats: list[tuple[int, int, int]] = []
        all_running = threading.Barrier(LOOPS)

        async def work(i: int) -> int:
            async def one(t: int) -> int:
                for k in range(rounds):
                    tag = f"{i}-{t}-{k}"
                    response = await client.get(f"{origin.base}/echo?tag={tag}")
                    assert response.status_code == 200
                    assert response.text == tag, (tag, response.text)
                    assert response.headers.get("x-tag") == tag
                    assert response.http_version == (
                        "HTTP/2" if proto == "h2" else "HTTP/1.1"
                    )
                return rounds

            done = sum(await together(*(one(t) for t in range(tasks))))
            # Every loop has its own connections: one HTTP/2 connection each.
            state = client.transport._state()  # type: ignore[attr-defined]
            n_open, _ = state.counts()
            if proto == "h2":
                assert n_open == 1
            await asyncio.to_thread(all_running.wait, 10)
            stats.append(client.transport.stats())  # type: ignore[attr-defined]
            await asyncio.to_thread(all_running.wait, 10)
            return done

        assert run_loops(LOOPS, work) == [tasks * rounds] * LOOPS
        assert all(s[0] == LOOPS for s in stats), stats
        # Each loop closed its own connections when it ended.
        assert client.transport.stats() == (0, 0, 0)  # type: ignore[attr-defined]
        asyncio.run(close_all(client))


def test_requests_on_uvloop_loops_stay_in_step() -> None:
    uvloop = pytest.importorskip("uvloop")

    async def warm() -> None:  # libuv opens process-wide descriptors once
        await asyncio.sleep(0)

    asyncio.run(warm(), loop_factory=uvloop.new_event_loop)
    with no_fd_leaks(), Origin() as origin:
        client = _client("h2", None)

        async def work(i: int) -> None:
            async def one(t: int) -> None:
                for k in range(10):
                    tag = f"{i}-{t}-{k}"
                    assert (
                        await client.get(f"{origin.base}/echo?tag={tag}")
                    ).text == tag

            await together(*(one(t) for t in range(8)))

        run_loops(LOOPS, work, loop_factory=uvloop.new_event_loop)
        asyncio.run(close_all(client))


def test_a_shared_cookie_jar_is_written_from_every_loop() -> None:
    """One jar, written by every loop at once; each loop reads its own writes."""
    with no_fd_leaks(), Origin() as origin:
        client = _client("h1", None, cookies=True)
        rounds = 40

        async def work(i: int) -> None:
            async def own() -> None:
                for k in range(rounds):
                    response = await client.get(
                        f"{origin.base}/cookie?name=own{i}&value={k}"
                    )
                    sent = dict(
                        part.split("=", 1) for part in response.text.split("; ") if part
                    )
                    if k:
                        assert sent.get(f"own{i}") == str(k - 1), sent

            async def noise(t: int) -> None:
                for k in range(rounds):
                    await client.get(f"{origin.base}/cookie?name=n{i}x{t}&value={k}")

            await together(own(), *(noise(t) for t in range(6)))

        run_loops(LOOPS, work)
        jar = client.cookies
        assert jar is not None
        for i in range(LOOPS):
            assert jar[f"own{i}"] == str(rounds - 1)  # type: ignore[index]
            for t in range(6):
                assert jar[f"n{i}x{t}"] == str(rounds - 1)  # type: ignore[index]
        asyncio.run(close_all(client))


@pytest.mark.parametrize("proto", ["h1", "h2"])
def test_close_from_thread_0_while_loops_are_mid_request(proto: str) -> None:
    """`aclose` on thread 0 ends every loop's requests; nothing hangs or leaks."""
    per_loop = 6
    arrived = threading.Event()
    with no_fd_leaks(), Origin(arrived=arrived, slow_target=LOOPS * per_loop) as origin:
        client = _client(proto, None)
        outcomes: list[str] = []
        lock = threading.Lock()

        async def work(i: int) -> None:
            async def one() -> None:
                try:
                    await client.get(f"{origin.base}/slow")
                except ClientError as exc:
                    with lock:
                        outcomes.append(type(exc).__name__)
                else:  # pragma: no cover - the server never answers
                    raise AssertionError("a request outlived the client")

            await together(*(one() for _ in range(per_loop)))
            with pytest.raises(ClientError, match="closed"):
                await client.get(f"{origin.base}/echo?tag=after")

        closer_done: list[float] = []

        def closer() -> None:
            if arrived.wait(20):  # every request reached the origin
                started = time.monotonic()
                asyncio.run(close_all(client))
                closer_done.append(time.monotonic() - started)

        thread = threading.Thread(target=closer)
        thread.start()
        run_loops(LOOPS, work, timeout=30)
        thread.join(10)
        assert not thread.is_alive()
        assert len(outcomes) == LOOPS * per_loop
        assert closer_done, "the requests did not all reach the origin"
        assert closer_done[0] < 4.0, closer_done
        # Closing again, now that every loop has ended, is safe.
        asyncio.run(close_all(client))


def test_close_after_some_loops_have_ended() -> None:
    """Loops that already ended are not waited for, and never called into."""
    with no_fd_leaks(), Origin() as origin:
        client = _client("h1", None)
        early = LOOPS // 2
        ended = threading.Barrier(LOOPS + 1)
        closed = threading.Event()

        async def work(i: int) -> None:
            assert (await client.get(f"{origin.base}/echo?tag={i}")).text == str(i)
            if i < early:
                ended.wait(10)  # this loop ends now, with its connections open
                return
            await asyncio.to_thread(ended.wait, 10)
            await asyncio.to_thread(closed.wait, 10)
            with pytest.raises(ClientError):
                await client.get(f"{origin.base}/echo?tag=x")

        took: list[float] = []

        def closer() -> None:
            ended.wait(10)
            time.sleep(0.2)  # the early loops are closed by now
            started = time.monotonic()
            asyncio.run(close_all(client))
            took.append(time.monotonic() - started)
            closed.set()

        thread = threading.Thread(target=closer)
        thread.start()
        run_loops(LOOPS, work, timeout=30)
        thread.join(10)
        assert not thread.is_alive()
        assert took
        assert took[0] < 4.0, took


def test_compressed_bodies_through_thread_local_codec_pools() -> None:
    """Every loop decodes zstd, Brotli and gzip bodies at once, all correct.

    The decoders come from the codec pools (per thread), and the server's
    loop takes its encoders from the same per-thread pools.
    """
    with no_fd_leaks(), Origin() as origin:
        client = _client("h2", None)
        codings = ("zstd", "br", "gzip")

        async def work(i: int) -> None:
            async def one(t: int) -> None:
                for k in range(12):
                    coding = codings[(i + t + k) % 3]
                    tag = f"{i}-{t}-{k}"
                    response = await client.get(
                        f"{origin.base}/big?tag={tag}",
                        headers={"accept-encoding": coding},
                    )
                    assert response.decoded_from == coding
                    assert response.text == (tag + " ") * 4000

            await together(*(one(t) for t in range(6)))

        run_loops(LOOPS, work)
        asyncio.run(close_all(client))


def test_a_threaded_server_calls_out_through_a_shared_client() -> None:
    """`STARIO_THREADS=N`: bootstrap opens one client, every worker loop calls it.

    The client is immortal because bootstrap ran for several loops; each
    worker loop's client connections close at its drain, and bootstrap's
    `async with` closes the client after the workers stopped.
    """
    if not reuseport_supported(unix=False):
        # Windows: the server runs one loop, so bootstrap's client is not shared.
        pytest.skip("SO_REUSEPORT is required for STARIO_THREADS>1")
    with no_fd_leaks(), Origin() as upstream:
        port = free_port()
        apps: list[App] = []
        clients: list[Client] = []
        loops_seen: set[int] = set()
        lock = threading.Lock()

        async def bootstrap(app: App, span: Any):
            apps.append(app)
            async with Client(base_url=upstream.base, timeout=20.0) as api:
                clients.append(api)

                async def relay(c: Any, w: Any) -> None:
                    tag = c.req.query.get("tag") or ""
                    with lock:
                        loops_seen.add(threading.get_ident())
                    response = await api.get("/echo", params={"tag": tag})
                    w.text(response.text)

                app.add(Route("GET", "/relay"), relay)
                yield

        server = Server(
            bootstrap,
            JsonTracer(StringIO()),
            config=ServerConfig(
                host="127.0.0.1",
                port=port,
                graceful_shutdown_timeout=2.0,
                threads=LOOPS,
            ),
        )
        errors: list[BaseException] = []

        def serve() -> None:
            try:
                with server.tracer:
                    asyncio.run(server.serve())
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=serve, name="server")
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not apps or not clients:
                assert time.monotonic() < deadline, "the server did not start"
                time.sleep(0.01)
            assert _immortal(clients[0])
            assert _immortal(clients[0].transport)

            async def work(i: int) -> None:
                async with Client(
                    base_url=f"http://127.0.0.1:{port}", timeout=20.0
                ) as caller:
                    for _ in range(100):  # until the listeners are up
                        try:
                            await caller.get("/relay", params={"tag": "warm"})
                            break
                        except ClientError:
                            await asyncio.sleep(0.05)
                    for k in range(30):
                        tag = f"{i}-{k}"
                        response = await caller.get("/relay", params={"tag": tag})
                        assert response.text == tag

            run_loops(LOOPS, work)
        finally:
            if apps:
                apps[0].signal_shutdown()
            thread.join(15)
        assert not thread.is_alive(), "the server did not stop"
        assert errors == []
        assert loops_seen
        assert clients[0].transport.stats() == (0, 0, 0)  # type: ignore[attr-defined]
