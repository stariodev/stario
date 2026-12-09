"""The network transport against a real Stario server on loopback.

Requests, the HTTP/1.1 pool, the per-host limit, decoding, limits, tracing
and closing. Every test checks that it leaves no socket, task or tick entry
behind (`no_leaks`). The clock is virtual (`VirtualTimeLoop`), with real
sockets.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncGenerator, AsyncIterator

import pytest

from stario import App, Context, Route, Writer
from stario.http.client import (
    AppTransport,
    Client,
    ClientError,
    ConnectError,
    Transport,
)
from stario.http.compression import CompressionConfig
from stario.testing import TestTracer
from stario_cython.protocol import loop_connections
from tests.client.net import Served, serve_app, settle

pytestmark = pytest.mark.usefixtures("no_leaks")


def echo_app() -> App:
    app = App()

    async def echo(c: Context, w: Writer) -> None:
        body = await c.req.body()
        w.json(
            {
                "method": c.req.method,
                "path": c.req.path,
                "accept_encoding": c.req.headers.get("accept-encoding"),
                "proxy_authorization": c.req.headers.get("proxy-authorization"),
                "host": c.req.headers.get("host"),
                "body": body.decode(),
                "version": c.req.protocol_version,
            }
        )

    async def big(c: Context, w: Writer) -> None:
        w.text("x" * int(c.req.query.get("n", "100000")))

    async def close(c: Context, w: Writer) -> None:
        w.headers.set("connection", "close")
        w.text("bye")

    app.add(Route("GET /"), echo)
    app.add(Route("POST /"), echo)
    app.add(Route("GET /echo"), echo)
    app.add(Route("POST /echo"), echo)
    app.add(Route("GET /big"), big)
    app.add(Route("GET /close"), close)
    return app


@pytest.fixture
async def server() -> AsyncIterator[Served]:
    async with serve_app(echo_app()) as served:
        yield served


# -- requests -------------------------------------------------------------------


async def test_get_and_post_over_tcp(server: Served) -> None:
    async with Client(base_url=server.base) as api:
        r = await api.get("/echo")
        assert r.status_code == 200
        assert r.http_version == "HTTP/1.1"
        assert r.json()["method"] == "GET"
        r = await api.post("/echo", json={"a": 1})
        assert r.json()["body"] == '{"a":1}'


async def test_accept_encoding_is_added_unless_the_caller_set_it(
    server: Served,
) -> None:
    async with Client(base_url=server.base) as api:
        assert (await api.get("/echo")).json()["accept_encoding"] == "zstd, br, gzip"
        mine = await api.get("/echo", headers={"accept-encoding": "identity"})
        assert mine.json()["accept_encoding"] == "identity"


async def test_the_in_memory_transport_does_not_add_accept_encoding() -> None:
    async with Client(base_url="http://app", transport=AppTransport(echo_app())) as api:
        assert (await api.get("/echo")).json()["accept_encoding"] is None


async def test_compressed_bodies_are_decoded() -> None:
    app = echo_app()
    compression = CompressionConfig(min_size=10)
    async with (
        serve_app(app, compression=compression) as served,
        Client(base_url=served.base) as api,
    ):
        r = await api.get("/big", params={"n": "200000"})
        assert r.decoded_from in ("zstd", "br", "gzip")
        assert "content-encoding" not in r.headers
        assert r.text == "x" * 200000
        for coding in ("gzip", "br", "zstd"):
            r = await api.get(
                "/big", params={"n": "50000"}, headers={"accept-encoding": coding}
            )
            assert r.decoded_from == coding
            assert "content-encoding" not in r.headers
            assert r.text == "x" * 50000


async def test_refused_connection_is_a_connect_error() -> None:
    from tests.client.net import free_port

    async with Client(base_url=f"http://127.0.0.1:{free_port()}") as api:
        with pytest.raises(ConnectError, match="Could not connect"):
            await api.get("/")


async def test_unresolvable_host_is_a_connect_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import socket

    loop = asyncio.get_running_loop()

    async def fail(*args: object, **kwargs: object) -> list[object]:
        raise socket.gaierror(socket.EAI_NONAME, "nodename nor servname provided")

    monkeypatch.setattr(loop, "getaddrinfo", fail)
    async with Client(base_url="http://no-such-host.invalid") as api:
        with pytest.raises(ConnectError, match="Could not resolve the host"):
            await api.get("/")


async def test_settings_are_checked() -> None:
    with pytest.raises(TypeError, match="SSLContext"):
        Transport(tls=False)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="max_connections_per_host"):
        Transport(max_connections_per_host=0)
    with pytest.raises(ValueError, match="http:// proxy"):
        Transport(proxy="socks5://127.0.0.1:1080")


# -- the pool ---------------------------------------------------------------------


async def test_a_connection_is_reused_after_a_whole_response(server: Served) -> None:
    async with Client(base_url=server.base) as api:
        for _ in range(5):
            assert (await api.get("/echo")).status_code == 200
        assert server.accepted == 1
        assert "connections=1 idle=1" in repr(api)


async def test_a_response_not_read_to_the_end_closes_its_connection(
    server: Served,
) -> None:
    async with Client(base_url=server.base) as api:
        async with api.stream(
            "GET",
            "/big",
            params={"n": "2000000"},
            headers={"accept-encoding": "identity"},
        ) as r:
            async for _ in r.iter_bytes():
                break
        await settle(2)
        assert "connections=0" in repr(api)
        assert (await api.get("/echo")).status_code == 200
        assert server.accepted == 2


async def test_a_stream_read_to_the_end_keeps_its_connection(server: Served) -> None:
    async with Client(base_url=server.base) as api:
        for _ in range(3):
            async with api.stream("GET", "/big", params={"n": "300000"}) as r:
                assert len(await r.body()) == 300000
        assert server.accepted == 1


async def test_connection_close_is_not_reused(server: Served) -> None:
    async with Client(base_url=server.base) as api:
        assert (await api.get("/close")).text == "bye"
        assert (await api.get("/close")).text == "bye"
        assert server.accepted == 2


async def test_parallel_requests_open_parallel_connections(server: Served) -> None:
    async with Client(base_url=server.base) as api:
        results = await asyncio.gather(*(api.get("/echo") for _ in range(8)))
        assert all(r.status_code == 200 for r in results)
        assert server.accepted == 8
        assert "connections=8 idle=8" in repr(api)


async def test_the_per_host_limit_holds_and_requests_wait() -> None:
    app = App()
    running = 0
    peak = 0

    async def slow(c: Context, w: Writer) -> None:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.5)
        running -= 1
        w.text("done")

    app.add(Route("GET /slow"), slow)
    async with serve_app(app) as served:
        transport = Transport(max_connections_per_host=2)
        async with Client(base_url=served.base, transport=transport) as api:
            results = await asyncio.gather(*(api.get("/slow") for _ in range(7)))
            assert [r.text for r in results] == ["done"] * 7
            assert served.accepted == 2
            assert served.peak == 2
            assert peak == 2
        await transport.aclose()


async def test_a_request_waiting_for_the_limit_times_out_and_leaves_the_queue() -> None:
    app = echo_app()
    async with serve_app(app) as served:
        transport = Transport(max_connections_per_host=1)
        async with Client(base_url=served.base, transport=transport) as api:
            async with api.stream("GET", "/big", params={"n": "1000000"}) as held:
                with pytest.raises(TimeoutError):
                    await api.get("/echo", timeout=2.0)
                state = getattr(asyncio.get_running_loop(), transport._slot)
                assert not any(state.waiters.values())
                await held.body()
            # The slot is free again.
            assert (await api.get("/echo")).status_code == 200
        await transport.aclose()


async def test_idle_connections_close_after_idle_connection_timeout(
    server: Served,
) -> None:
    loop = asyncio.get_running_loop()
    transport = Transport(idle_connection_timeout=5.0)
    async with Client(base_url=server.base, transport=transport) as api:
        await api.get("/echo")
        pooled_at = loop.time()
        while "connections=1" in repr(api):
            await asyncio.sleep(0.25)
        closed_after = loop.time() - pooled_at
        # Never early, at most one tick (1 s) late, plus the 0.25 s polling step.
        assert 5.0 <= closed_after <= 6.0 + 0.25 + 0.01
        await settle(2)
        assert server.open == 0
        assert (await api.get("/echo")).status_code == 200
        assert server.accepted == 2
    await transport.aclose()


# -- tracing ------------------------------------------------------------------------


async def test_tracing_events_on_the_request_span(server: Served) -> None:
    tracer = TestTracer()
    with tracer:
        root = tracer.create("handler")
        root.start()
        async with Client(base_url=server.base) as api:
            await api.get("/echo", span=root)
            await api.get("/echo", span=root)
        root.end()
    first = tracer.find_span("client.request")
    assert first is not None
    names = [e.name for e in first.events]
    assert "client.connect" in names
    assert "client.first_byte" in names
    assert "client.connection_reused" not in names
    steps = [s for s in tracer._finished if s.name == "client.request"]
    assert len(steps) == 2
    assert "client.connection_reused" in [e.name for e in steps[1].events]
    assert "client.connect" not in [e.name for e in steps[1].events]


# -- closing ------------------------------------------------------------------------


async def test_client_exit_closes_its_connections(server: Served) -> None:
    async with Client(base_url=server.base) as api:
        await api.get("/echo")
    await settle(2)
    assert server.open == 0
    assert "loops=0 connections=0" in repr(api)
    with pytest.raises(ClientError, match="closed"):
        await api.get("/echo")


async def test_a_shared_transport_is_closed_by_its_owner(server: Served) -> None:
    transport = Transport()
    async with Client(base_url=server.base, transport=transport) as api:
        await api.get("/echo")
    assert "connections=1" in repr(transport)  # the client did not own it
    await transport.aclose()
    await transport.aclose()  # twice is fine
    await settle(2)
    assert server.open == 0
    assert "closed" in repr(transport)


async def test_a_draining_server_closes_idle_client_connections(server: Served) -> None:
    loop = asyncio.get_running_loop()
    async with Client(base_url=server.base) as api:
        await api.get("/echo")
        async with api.stream("GET", "/big", params={"n": "500000"}) as busy:
            loop_connections(loop).drain_clients()
            await settle(2)
            assert "connections=1 idle=0" in repr(api)  # only the busy one is left
            await busy.body()
        await settle(2)
        assert "connections=0" in repr(api)  # not kept for reuse after the drain
        assert server.open == 0


def test_a_loop_that_ends_closes_its_connections() -> None:
    """`asyncio.run` in a thread leaves no socket, even with the client left open."""
    from tests.client.net import open_fds

    seen: dict[str, object] = {}

    def run() -> None:
        async def job() -> None:
            async with serve_app(echo_app()) as served:
                api = Client(base_url=served.base)  # never closed
                await api.get("/echo")
                seen["before"] = repr(api)
                seen["api"] = api

        asyncio.run(job())

    before = open_fds()
    thread = threading.Thread(target=run)
    thread.start()
    thread.join(30)
    assert "connections=1" in str(seen["before"])
    assert "loops=0 connections=0" in repr(seen["api"])
    assert open_fds() - before == set()


async def test_aclose_closes_the_connections_of_another_loop(server: Served) -> None:
    transport = Transport()
    api = Client(base_url=server.base, transport=transport)
    ready = threading.Event()
    stop = threading.Event()
    other: dict[str, object] = {}

    def run() -> None:
        async def job() -> None:
            await api.get("/echo")
            other["loop"] = asyncio.get_running_loop()
            ready.set()
            while not stop.is_set():
                await asyncio.sleep(0.01)

        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(job())
        finally:
            loop.close()

    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert await asyncio.to_thread(ready.wait, 10)
        assert "loops=1 connections=1" in repr(transport)
        await transport.aclose()
        assert "loops=0" in repr(transport)
    finally:
        stop.set()
        await asyncio.to_thread(thread.join, 10)
    await settle(2)
    assert server.open == 0


async def test_the_server_drain_closes_its_loops_client_connections() -> None:
    """A Stario server shares its tick with the client and drains its connections."""
    from io import StringIO

    from stario.http.config import ServerConfig
    from stario.http.server import Server
    from stario.telemetry.json import JsonTracer
    from tests.client.net import free_port

    shared = Transport()  # nobody closes it: only the drain can
    apps: list[App] = []
    async with serve_app(echo_app()) as upstream:

        async def bootstrap(app: App, span: object) -> AsyncGenerator[None]:
            api = Client(base_url=upstream.base, transport=shared)

            async def call(c: Context, w: Writer) -> None:
                w.text((await api.get("/echo")).json()["method"])

            app.add(Route("GET /call"), call)
            apps.append(app)
            yield

        port = free_port()
        server = Server(
            bootstrap,
            JsonTracer(StringIO()),
            config=ServerConfig(
                host="127.0.0.1", port=port, graceful_shutdown_timeout=1.0
            ),
        )

        async def run() -> None:
            with server.tracer:
                await server.serve()

        task = asyncio.create_task(run())
        async with Client(base_url=f"http://127.0.0.1:{port}") as caller:
            text = ""
            for _ in range(200):
                try:
                    text = (await caller.get("/call")).text
                    break
                except ConnectError:
                    await asyncio.sleep(0.01)
            assert text == "GET"
        assert "connections=1 idle=1" in repr(shared)
        apps[0].signal_shutdown()
        await task
        await settle(2)
        assert "connections=0" in repr(shared)
        assert upstream.open == 0
    await shared.aclose()
