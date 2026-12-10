"""Responses nobody closes, and closing a transport whose loops are gone.

A response that is dropped, or held by an error, must not keep its socket,
its pool slot or its deadline: the tick ends it when its deadline passes,
a finalizer ends it when it is collected, and closing the transport takes
everything of it off every tick.
"""

from __future__ import annotations

import asyncio
import gc
import threading
import time
import warnings
from collections.abc import AsyncIterator
from typing import Any

import pytest

from stario import App, Context, Route, Writer
from stario.http.client import Client, Request, Response, Send, Transport
from stario_cython.protocol import loop_connections
from tests.client.net import TIMER_SLACK, Served, open_fds, serve_app, settle

pytestmark = pytest.mark.usefixtures("no_leaks")


def app() -> App:
    a = App()

    async def hello(c: Context, w: Writer) -> None:
        w.text("hello")

    a.add(Route("GET /"), hello)
    return a


@pytest.fixture
async def server() -> AsyncIterator[Served]:
    async with serve_app(app()) as served:
        yield served


class Unauthorized(Exception):
    pass


def raise_after_send(kept: list[Response] | None = None) -> Any:
    """A middleware that drops the response by raising (as on a 401)."""

    def wrap(send: Send) -> Send:
        async def run(request: Request) -> Response:
            response = await send(request)
            if kept is not None:
                kept.append(response)
            raise Unauthorized

        return run

    return wrap


def state_of(transport: Transport) -> Any:
    return getattr(asyncio.get_running_loop(), transport._slot)


async def test_the_tick_ends_responses_nobody_closes(server: Served) -> None:
    loop = asyncio.get_running_loop()
    ticks = loop_connections(loop)
    kept: list[Response] = []  # held, so only the tick can act
    transport = Transport()
    before = len(open_fds())
    async with Client(
        base_url=server.base,
        transport=transport,
        timeout=5.0,
        middleware=[raise_after_send(kept)],
    ) as api:
        for _ in range(100):
            with pytest.raises(Unauthorized):
                await api.get("/")
        state = state_of(transport)
        assert len(open_fds()) - before >= 100
        assert sum(state.open.values()) == 100
        assert ticks.watched == 200  # 100 connections, 100 deadlines
        await asyncio.sleep(6.5)  # past the 5 s deadline, plus a tick
        await settle(2)
        assert len(open_fds()) - before <= 0
        assert sum(state.open.values()) == 0
        assert ticks.watched == 0
    await transport.aclose()
    del kept


async def test_a_dropped_response_is_finalized(server: Served) -> None:
    ticks = loop_connections(asyncio.get_running_loop())
    transport = Transport(max_connections_per_host=1)
    async with Client(base_url=server.base, transport=transport, timeout=None) as api:
        response = await api.send(api.build_request("GET", "/"))
        assert response.status_code == 200
        held = [response]
        del response
        with pytest.warns(ResourceWarning, match=r"client\.stream"):
            held.clear()  # the last reference: the finalizer runs here
        await settle(1)
        assert sum(state_of(transport).open.values()) == 0
        # The only slot is free: this would wait forever otherwise.
        assert (await api.get("/", timeout=5.0)).text == "hello"
    await transport.aclose()
    assert ticks.watched == 0


async def test_responses_held_by_an_error_are_finalized_without_a_timeout(
    server: Served,
) -> None:
    ticks = loop_connections(asyncio.get_running_loop())
    transport = Transport()
    before = len(open_fds())
    async with Client(
        base_url=server.base,
        transport=transport,
        timeout=None,
        middleware=[raise_after_send()],
    ) as api:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            for _ in range(50):
                with pytest.raises(Unauthorized):
                    await api.get("/")
            gc.collect()
            await settle(2)
        assert sum(issubclass(w.category, ResourceWarning) for w in caught) == 50
        assert sum(state_of(transport).open.values()) == 0
        assert len(open_fds()) - before <= 0
    await transport.aclose()
    assert ticks.watched == 0


async def test_closing_the_transport_takes_everything_off_the_tick(
    server: Served,
) -> None:
    ticks = loop_connections(asyncio.get_running_loop())
    kept: list[Response] = []
    transport = Transport()
    api = Client(
        base_url=server.base,
        transport=transport,
        timeout=None,
        middleware=[raise_after_send(kept)],
    )
    for _ in range(10):
        with pytest.raises(Unauthorized):
            await api.get("/")
    assert ticks.watched == 20
    await transport.aclose()
    assert ticks.watched == 0
    assert transport.stats() == (0, 0, 0)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ResourceWarning)
        kept.clear()
        gc.collect()
    await settle(2)


# -- closing when the loop is gone ------------------------------------------


def _run_in_thread(upstream_port: int, transport: Transport, *, close: bool) -> Any:
    """A loop in a thread that makes one request and stops (and maybe closes)."""
    out: dict[str, Any] = {}

    def run() -> None:
        loop = asyncio.new_event_loop()
        out["loop"] = loop

        async def job() -> None:
            api = Client(
                base_url=f"http://127.0.0.1:{upstream_port}", transport=transport
            )
            await api.get("/")

        loop.run_until_complete(job())  # stopped, not closed
        if close:
            loop.close()  # without shutdown_asyncgens

    thread = threading.Thread(target=run)
    thread.start()
    thread.join(10)
    return out["loop"]


def _finish(loop: asyncio.AbstractEventLoop) -> None:
    loop.run_until_complete(asyncio.sleep(0))
    loop.close()


@pytest.mark.parametrize("close", [False, True], ids=["stopped", "closed"])
async def test_aclose_never_waits_on_a_loop_that_is_not_running(
    server: Served, close: bool
) -> None:
    transport = Transport()
    other = await asyncio.to_thread(_run_in_thread, server.port, transport, close=close)
    assert transport.stats() == (1, 1, 1)
    t0 = time.monotonic()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ResourceWarning)
        await transport.aclose()
        assert time.monotonic() - t0 < 1.0
        assert transport.stats() == (0, 0, 0)
        assert transport._states == {}
        assert loop_connections(other).watched == 0
        if not close:
            await asyncio.to_thread(_finish, other)  # runs the scheduled closes
        gc.collect()
    await settle(4)


async def test_aclose_from_another_thread(server: Served) -> None:
    transport = Transport()
    other = await asyncio.to_thread(_run_in_thread, server.port, transport, close=False)
    t0 = time.monotonic()
    await asyncio.to_thread(asyncio.run, transport.aclose())
    assert time.monotonic() - t0 < 1.0
    assert transport.stats() == (0, 0, 0)
    assert loop_connections(other).watched == 0
    await asyncio.to_thread(_finish, other)
    await settle(4)


# -- a response that is held but never read ------------------------------------


class Denied(Exception):
    def __init__(self, response: Response) -> None:
        super().__init__("401")
        self.response = response


def raise_on_401(send: Send) -> Send:
    async def run(request: Request) -> Response:
        response = await send(request)
        if response.status_code == 401:
            raise Denied(response)
        return response

    return run


def app_with_401() -> App:
    a = app()

    async def denied(c: Context, w: Writer) -> None:
        w.text("no", status=401)

    a.add(Route("GET /denied"), denied)
    return a


async def test_a_response_held_but_never_read_frees_its_slot() -> None:
    loop = asyncio.get_running_loop()
    ticks = loop_connections(loop)
    transport = Transport(max_connections_per_host=1, idle_connection_timeout=5.0)
    async with (
        serve_app(app_with_401()) as served,
        Client(
            base_url=served.base,
            transport=transport,
            timeout=None,
            middleware=[raise_on_401],
        ) as api,
    ):
        with pytest.raises(Denied) as info:
            await api.send(api.build_request("GET", "/denied"))
        kept = info.value  # its traceback and attribute keep the response alive
        t0 = loop.time()
        # The only slot is held: this waits until the tick ends the unread one.
        assert (await api.get("/", timeout=None)).text == "hello"
        waited = loop.time() - t0
        assert 5.0 - TIMER_SLACK <= waited <= 6.0 + 0.05, waited
        with pytest.raises(TimeoutError, match="never read"):
            await kept.response.body()
        del kept, info
    await transport.aclose()
    assert ticks.watched == 0


async def test_a_stream_read_slowly_is_not_cut_by_the_unread_rule() -> None:
    from tests.client.net import Raw, read_request, serve_raw

    async def trickle(raw: Raw, reader: asyncio.StreamReader, writer: Any) -> None:
        await read_request(reader)
        writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: 6\r\n\r\n")
        for _ in range(6):
            await asyncio.sleep(1.5)
            writer.write(b"x")
        await reader.read()

    transport = Transport(idle_connection_timeout=2.0)
    async with (
        serve_raw(trickle) as raw,
        Client(base_url=raw.base, transport=transport, timeout=None) as api,
        api.stream("GET", "/") as r,
    ):
        got = b""
        async for piece in r.iter_bytes():
            got += piece
            await asyncio.sleep(1.0)  # a slow reader too
        assert got == b"x" * 6
    await transport.aclose()


async def test_reading_after_the_deadline_ended_the_response_is_a_timeout(
    server: Served,
) -> None:
    loop = asyncio.get_running_loop()
    async with Client(base_url=server.base, timeout=3.0) as api:
        request = api.build_request("GET", "/")
        request.deadline = loop.time() + 3.0
        response = await api.send(request)
        await asyncio.sleep(4.5)  # the tick ends it: nobody was reading
        with pytest.raises(TimeoutError, match=r"deadline \(timeout\) passed"):
            await response.body()
