"""The network transport against hostile peers: raw asyncio servers on loopback.

Deadlines run on the loop's tick, here a virtual clock (`VirtualTimeLoop`):
each one fires never early and at most one tick (1 s) late. The retry rule,
cancellation at every stage, and limits measured in memory. Every test
checks that it leaves no socket, task or tick entry behind.
"""

from __future__ import annotations

import asyncio
import socket
import struct
import threading
import time
import tracemalloc
from collections.abc import AsyncIterator
from typing import Any

import pytest

from stario.http.client import (
    Client,
    ConnectError,
    ProtocolError,
    ResponseTooLarge,
    Transport,
)
from tests.client.net import Raw, ok, read_request, serve_raw, settle

pytestmark = pytest.mark.usefixtures("no_leaks")

EPS = 0.05


def assert_on_time(elapsed: float, limit: float) -> None:
    # A deadline before the next tick has a timer of its own: on time, give
    # or take the rounding of loop times.
    from tests.client.net import TIMER_SLACK

    assert limit - TIMER_SLACK <= elapsed <= limit + EPS, (elapsed, limit)


async def never_answer(raw: Raw, reader: asyncio.StreamReader, writer: Any) -> None:
    await reader.read()  # until the client leaves


# -- deadlines -----------------------------------------------------------------


async def test_a_server_that_never_answers_times_out_on_time() -> None:
    loop = asyncio.get_running_loop()
    async with serve_raw(never_answer) as raw, Client(base_url=raw.base) as api:
        t0 = loop.time()
        with pytest.raises(TimeoutError, match=r"No complete response within 5\.0s"):
            await api.get("/", timeout=5.0)
        assert_on_time(loop.time() - t0, 5.0)


async def test_a_stall_in_the_middle_of_the_head_times_out() -> None:
    async def half_head(raw: Raw, reader: asyncio.StreamReader, writer: Any) -> None:
        await read_request(reader)
        writer.write(b"HTTP/1.1 200 OK\r\ncontent-le")
        await reader.read()

    loop = asyncio.get_running_loop()
    async with serve_raw(half_head) as raw, Client(base_url=raw.base) as api:
        t0 = loop.time()
        with pytest.raises(TimeoutError):
            await api.get("/", timeout=3.0)
        assert_on_time(loop.time() - t0, 3.0)


async def test_a_stall_in_the_middle_of_the_body_hits_idle_timeout() -> None:
    async def half_body(raw: Raw, reader: asyncio.StreamReader, writer: Any) -> None:
        await read_request(reader)
        writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: 100\r\n\r\n0123456789")
        await reader.read()

    loop = asyncio.get_running_loop()
    async with (
        serve_raw(half_body) as raw,
        Client(base_url=raw.base) as api,
        api.stream("GET", "/", stall_timeout=4.0) as r,
    ):
        t0 = loop.time()
        with pytest.raises(TimeoutError, match="stall_timeout"):
            await r.body()
        assert_on_time(loop.time() - t0, 4.0)


async def test_a_slow_drip_never_beats_the_whole_timeout() -> None:
    async def drip(raw: Raw, reader: asyncio.StreamReader, writer: Any) -> None:
        await read_request(reader)
        writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: 1000\r\n\r\n")
        for _ in range(1000):
            await asyncio.sleep(0.5)
            writer.write(b"x")

    loop = asyncio.get_running_loop()
    async with (
        serve_raw(drip) as raw,
        Client(base_url=raw.base, stall_timeout=2.0) as api,
    ):
        t0 = loop.time()
        with pytest.raises(TimeoutError, match=r"No complete response within 6\.0s"):
            await api.get("/", timeout=6.0)
        assert_on_time(loop.time() - t0, 6.0)


async def test_connect_timeout_covers_the_tls_handshake() -> None:
    loop = asyncio.get_running_loop()
    transport = Transport(connect_timeout=2.0)
    async with (
        serve_raw(never_answer) as raw,
        Client(base_url=f"https://127.0.0.1:{raw.port}", transport=transport) as api,
    ):
        t0 = loop.time()
        with pytest.raises(TimeoutError, match="connect_timeout"):
            await api.get("/")
        assert_on_time(loop.time() - t0, 2.0)
    await transport.aclose()


async def test_connect_timeout_covers_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    loop = asyncio.get_running_loop()
    hung: list[asyncio.Future[Any]] = []

    async def hang(*args: object, **kwargs: object) -> Any:
        future = loop.create_future()
        hung.append(future)
        return await future

    monkeypatch.setattr(loop, "getaddrinfo", hang)
    transport = Transport(connect_timeout=3.0)
    async with Client(base_url="http://slow-dns.test", transport=transport) as api:
        t0 = loop.time()
        with pytest.raises(TimeoutError, match="connect_timeout"):
            await api.get("/")
        assert_on_time(loop.time() - t0, 3.0)
    assert hung
    assert hung[0].cancelled()
    await transport.aclose()


async def test_the_exchange_deadline_also_covers_sending_the_body() -> None:
    async def stalled_upload() -> AsyncIterator[bytes]:
        yield b"start"
        await asyncio.sleep(3600)
        yield b"never"

    loop = asyncio.get_running_loop()
    async with serve_raw(never_answer) as raw, Client(base_url=raw.base) as api:
        t0 = loop.time()
        with pytest.raises(TimeoutError):
            await api.post("/", content=stalled_upload(), timeout=4.0)
        assert_on_time(loop.time() - t0, 4.0)
        t0 = loop.time()
        with pytest.raises(TimeoutError, match="stall_timeout"):
            async with api.stream(
                "POST", "/", content=stalled_upload(), stall_timeout=2.0
            ):
                pass
        assert_on_time(loop.time() - t0, 2.0)


def test_deadlines_fire_on_a_real_clock() -> None:
    """The same tick on a plain asyncio loop, measured in wall time."""

    async def job() -> float:
        async with serve_raw(never_answer) as raw, Client(base_url=raw.base) as api:
            t0 = time.monotonic()
            with pytest.raises(TimeoutError):
                await api.get("/", timeout=1.0)
            return time.monotonic() - t0

    elapsed = asyncio.run(job())
    assert 1.0 <= elapsed <= 2.0 + 0.5, elapsed


# -- hostile responses ---------------------------------------------------------


async def test_a_response_followed_by_garbage_is_not_reused() -> None:
    async def garbage(raw: Raw, reader: asyncio.StreamReader, writer: Any) -> None:
        while True:
            raw.requests.append(await read_request(reader))
            writer.write(ok(b"fine") + b"GARBAGE\r\n\r\n")

    async with serve_raw(garbage) as raw, Client(base_url=raw.base) as api:
        assert (await api.get("/")).text == "fine"
        await settle(2)
        assert (await api.get("/")).text == "fine"
        assert raw.connections == 2


@pytest.mark.parametrize("split", ["whole", "parts", "bytes"])
async def test_a_response_is_read_the_same_however_it_is_split(split: str) -> None:
    answer = (
        b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\nx-a: 1\r\n\r\n"
        b"5\r\nhello\r\n6\r\n world\r\n0\r\nx-trailer: t\r\n\r\n"
    )

    async def send(raw: Raw, reader: asyncio.StreamReader, writer: Any) -> None:
        await read_request(reader)
        step = {"whole": len(answer), "parts": 7, "bytes": 1}[split]
        for i in range(0, len(answer), step):
            writer.write(answer[i : i + step])
            await writer.drain()
            await asyncio.sleep(0.001)
        await reader.read()

    async with serve_raw(send) as raw, Client(base_url=raw.base) as api:
        r = await api.get("/")
        assert (r.status_code, r.text, r.headers.get("x-a")) == (
            200,
            "hello world",
            "1",
        )


@pytest.mark.parametrize(
    "answer",
    [
        b"HTTP/1.1 200 OK\r\ncontent-length: 3\r\ntransfer-encoding: chunked\r\n\r\n",
        b"HTTP/1.1 200 OK\r\ncontent-length: 3\r\ncontent-length: 4\r\n\r\nabc",
        b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\nzz\r\n",
        b"HTTP/2.0 200 OK\r\ncontent-length: 0\r\n\r\n",
        b"HTTP/1.1 101 Switching Protocols\r\n\r\n",
        b"NOT HTTP AT ALL\r\n\r\n",
    ],
)
async def test_malformed_responses_fail(answer: bytes) -> None:
    async def send(raw: Raw, reader: asyncio.StreamReader, writer: Any) -> None:
        await read_request(reader)
        writer.write(answer)
        await reader.read()

    async with serve_raw(send) as raw, Client(base_url=raw.base) as api:
        with pytest.raises(ProtocolError):
            await api.get("/")


async def test_a_body_cut_short_fails() -> None:
    async def short(raw: Raw, reader: asyncio.StreamReader, writer: Any) -> None:
        await read_request(reader)
        writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: 10\r\n\r\nabc")
        await writer.drain()

    async with serve_raw(short) as raw, Client(base_url=raw.base) as api:
        with pytest.raises(ProtocolError, match="middle of the response body"):
            await api.get("/")


def _reset(writer: Any) -> None:
    sock = writer.get_extra_info("socket")
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    writer.transport.abort()


async def test_a_reset_on_a_new_connection_fails_and_is_not_retried() -> None:
    async def reset(raw: Raw, reader: asyncio.StreamReader, writer: Any) -> None:
        await read_request(reader)
        _reset(writer)

    async with serve_raw(reset) as raw, Client(base_url=raw.base) as api:
        with pytest.raises(ProtocolError):
            await api.get("/")
        assert raw.connections == 1


async def test_a_large_head_fails_and_memory_stays_bounded() -> None:
    line = b"x-pad: " + b"v" * 16000 + b"\r\n"

    async def huge(raw: Raw, reader: asyncio.StreamReader, writer: Any) -> None:
        await read_request(reader)
        writer.write(b"HTTP/1.1 200 OK\r\n")
        for _ in range(1000):  # a 16 MB head, never ended
            writer.write(line)
            await writer.drain()

    async with serve_raw(huge) as raw, Client(base_url=raw.base) as api:
        tracemalloc.start()
        try:
            with pytest.raises(ProtocolError, match="max_header_bytes"):
                await api.get("/")
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    assert peak < 1_000_000, peak


async def test_a_large_body_raises_and_memory_stays_bounded() -> None:
    piece = b"x" * 65536

    async def huge(raw: Raw, reader: asyncio.StreamReader, writer: Any) -> None:
        await read_request(reader)
        writer.write(
            b"HTTP/1.1 200 OK\r\ncontent-length: %d\r\n\r\n" % (len(piece) * 400)
        )
        for _ in range(400):  # 26 MB
            writer.write(piece)
            await writer.drain()

    async with (
        serve_raw(huge) as raw,
        Client(base_url=raw.base, max_response_bytes=256 * 1024) as api,
    ):
        tracemalloc.start()
        try:
            with pytest.raises(ResponseTooLarge):
                await api.get("/")
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    assert peak < 2_000_000, peak


# -- the pool and the retry rule ---------------------------------------------------


async def test_an_idle_connection_the_server_closed_is_found_on_next_use() -> None:
    async def one_then_close(
        raw: Raw, reader: asyncio.StreamReader, writer: Any
    ) -> None:
        raw.requests.append(await read_request(reader))
        writer.write(ok(b"one"))  # keep-alive, then the server changes its mind
        await writer.drain()
        await asyncio.sleep(0.1)

    async with serve_raw(one_then_close) as raw, Client(base_url=raw.base) as api:
        assert (await api.get("/")).text == "one"
        await settle(4)
        assert "connections=0" in repr(api)
        assert (await api.get("/")).text == "one"
        assert raw.connections == 2
        assert len(raw.requests) == 2


def _closes_on_second_request(sent_bytes: bytes = b"") -> Any:
    """Answers the first request on a connection; on the second it reads the
    request and closes (after writing `sent_bytes`)."""

    async def handler(raw: Raw, reader: asyncio.StreamReader, writer: Any) -> None:
        raw.requests.append(await read_request(reader))
        writer.write(ok(b"first"))
        await writer.drain()
        raw.requests.append(await read_request(reader))
        if sent_bytes:
            writer.write(sent_bytes)
            await writer.drain()

    return handler


async def test_a_get_on_a_reused_connection_that_dies_is_retried_once() -> None:
    async with (
        serve_raw(_closes_on_second_request()) as raw,
        Client(base_url=raw.base) as api,
    ):
        assert (await api.get("/a")).text == "first"
        assert (await api.get("/b")).text == "first"  # the retry, on a new connection
        assert raw.connections == 2
        assert [r.split(b" ")[1] for r in raw.requests] == [b"/a", b"/b", b"/b"]


async def test_a_post_is_not_retried() -> None:
    async with (
        serve_raw(_closes_on_second_request()) as raw,
        Client(base_url=raw.base) as api,
    ):
        assert (await api.post("/a", content=b"1")).text == "first"
        with pytest.raises(ProtocolError, match="closed before the response head"):
            await api.post("/b", content=b"2")
        assert raw.connections == 1


async def test_a_post_with_an_idempotency_key_is_retried() -> None:
    async with (
        serve_raw(_closes_on_second_request()) as raw,
        Client(base_url=raw.base) as api,
    ):
        await api.post("/a", content=b"1")
        r = await api.post("/b", content=b"2", headers={"idempotency-key": "k1"})
        assert r.text == "first"
        assert raw.connections == 2


async def test_a_body_that_cannot_be_sent_again_is_not_retried() -> None:
    async def upload() -> AsyncIterator[bytes]:
        yield b"once"

    async with (
        serve_raw(_closes_on_second_request()) as raw,
        Client(base_url=raw.base) as api,
    ):
        await api.get("/a")
        with pytest.raises(ProtocolError):
            await api.request(
                "PUT", "/b", content=upload(), headers={"idempotency-key": "k"}
            )
        assert raw.connections == 1


async def test_a_failure_after_a_response_byte_is_not_retried() -> None:
    async with (
        serve_raw(_closes_on_second_request(b"HTTP/1.1 2")) as raw,
        Client(base_url=raw.base) as api,
    ):
        await api.get("/a")
        with pytest.raises(ProtocolError):
            await api.get("/b")
        assert raw.connections == 1


async def test_a_failure_on_a_new_connection_is_not_retried() -> None:
    async def close_at_once(
        raw: Raw, reader: asyncio.StreamReader, writer: Any
    ) -> None:
        raw.requests.append(await read_request(reader))

    async with serve_raw(close_at_once) as raw, Client(base_url=raw.base) as api:
        with pytest.raises(ProtocolError):
            await api.get("/")
        assert raw.connections == 1


# -- cancellation at every stage -----------------------------------------------


async def _cancel_soon(coro: Any, after: float = 0.2) -> None:
    task = asyncio.ensure_future(coro)
    await asyncio.sleep(after)
    assert not task.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_cancel_during_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    loop = asyncio.get_running_loop()
    hung: list[asyncio.Future[Any]] = []

    async def hang(*args: object, **kwargs: object) -> Any:
        future = loop.create_future()
        hung.append(future)
        return await future

    monkeypatch.setattr(loop, "getaddrinfo", hang)
    async with Client(base_url="http://slow-dns.test") as api:
        await _cancel_soon(api.get("/"))
        assert "connections=0" in repr(api)
    assert hung[0].cancelled()


async def test_cancel_during_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    loop = asyncio.get_running_loop()
    hung: list[asyncio.Future[Any]] = []

    async def hang(*args: object, **kwargs: object) -> Any:
        future = loop.create_future()
        hung.append(future)
        return await future

    monkeypatch.setattr(loop, "create_connection", hang)
    async with Client(base_url="http://127.0.0.1:9") as api:
        await _cancel_soon(api.get("/"))
    assert hung[0].cancelled()


async def test_cancel_during_the_tls_handshake() -> None:
    transport = Transport()
    async with (
        serve_raw(never_answer) as raw,
        Client(base_url=f"https://127.0.0.1:{raw.port}", transport=transport) as api,
    ):
        await _cancel_soon(api.get("/"))
        assert "connections=0" in repr(api)
    await transport.aclose()


async def test_cancel_while_writing_the_body() -> None:
    async def never_read(raw: Raw, reader: asyncio.StreamReader, writer: Any) -> None:
        await asyncio.sleep(3600)

    chunk = b"x" * (1024 * 1024)

    async def endless() -> AsyncIterator[bytes]:
        while True:
            yield chunk

    async with serve_raw(never_read) as raw, Client(base_url=raw.base) as api:
        await _cancel_soon(api.post("/", content=endless()), after=0.5)
        await settle(2)
        assert "connections=0" in repr(api)


async def test_cancel_while_reading_the_body() -> None:
    async def stall(raw: Raw, reader: asyncio.StreamReader, writer: Any) -> None:
        await read_request(reader)
        writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: 100\r\n\r\nabc")
        await asyncio.sleep(3600)

    async with serve_raw(stall) as raw, Client(base_url=raw.base) as api:

        async def read() -> None:
            async with api.stream("GET", "/") as r:
                await r.body()

        await _cancel_soon(read())
        await settle(2)
        assert "connections=0" in repr(api)


async def test_cancel_while_waiting_for_the_head() -> None:
    async with serve_raw(never_answer) as raw, Client(base_url=raw.base) as api:
        await _cancel_soon(api.get("/"))
        await settle(2)
        assert "connections=0" in repr(api)


def test_cancel_from_another_thread_is_plain_cancellation() -> None:
    """A cancel the tick did not ask for stays a CancelledError, also with deadlines set."""

    async def job() -> None:
        async with serve_raw(never_answer) as raw, Client(base_url=raw.base) as api:
            task = asyncio.ensure_future(api.get("/", timeout=30.0))
            await asyncio.sleep(0.2)
            threading.Thread(
                target=asyncio.get_running_loop().call_soon_threadsafe,
                args=(task.cancel,),
            ).start()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(job())


async def test_connect_error_names_the_address_and_how_to_fix() -> None:
    from tests.client.net import free_port

    port = free_port()
    async with Client(base_url=f"http://127.0.0.1:{port}") as api:
        with pytest.raises(ConnectError) as info:
            await api.get("/")
    text = str(info.value)
    assert f"127.0.0.1:{port}" in text
    assert "Help:" in text


async def test_http_version_says_what_the_server_spoke() -> None:
    async def old(raw: Raw, reader: asyncio.StreamReader, writer: Any) -> None:
        await read_request(reader)
        writer.write(b"HTTP/1.0 200 OK\r\n\r\nuntil close")
        await writer.drain()

    async with serve_raw(old) as raw, Client(base_url=raw.base) as api:
        r = await api.get("/")
        assert (r.http_version, r.text) == ("HTTP/1.0", "until close")
        await settle(2)
        assert "connections=0" in repr(api)  # HTTP/1.0 without keep-alive


# -- the idle timeout, measured from the last progress ---------------------------


def _trickle(gap: float, count: int = 20) -> Any:
    async def send(raw: Raw, reader: asyncio.StreamReader, writer: Any) -> None:
        await read_request(reader)
        writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: %d\r\n\r\n" % count)
        for _ in range(count):
            await asyncio.sleep(gap)
            writer.write(b"x")
        await reader.read()

    return send


async def test_a_gap_shorter_than_a_tick_but_over_idle_timeout_is_cut() -> None:
    loop = asyncio.get_running_loop()
    async with (
        serve_raw(_trickle(0.9)) as raw,
        Client(base_url=raw.base, timeout=None) as api,
        api.stream("GET", "/", stall_timeout=0.5) as r,
    ):
        t0 = loop.time()
        with pytest.raises(TimeoutError, match="stall_timeout"):
            await r.body()
        assert_on_time(loop.time() - t0, 0.5)


async def test_gaps_under_idle_timeout_are_never_cut() -> None:
    async with (
        serve_raw(_trickle(0.3, 12)) as raw,
        Client(base_url=raw.base, timeout=None) as api,
        api.stream("GET", "/", stall_timeout=0.5) as r,
    ):
        assert await r.body() == b"x" * 12


@pytest.mark.parametrize("idle", [0.2, 0.7, 1.7, 2.3])
async def test_idle_timeout_is_on_time(idle: float) -> None:
    loop = asyncio.get_running_loop()
    async with (
        serve_raw(never_answer) as raw,
        Client(base_url=raw.base, timeout=None) as api,
    ):
        t0 = loop.time()
        with pytest.raises(TimeoutError, match="stall_timeout"):
            async with api.stream("GET", "/", stall_timeout=idle):
                pass
        assert_on_time(loop.time() - t0, idle)


async def test_the_idle_timeout_also_cuts_a_slow_upload() -> None:
    async def upload() -> AsyncIterator[bytes]:
        for _ in range(20):
            yield b"x"
            await asyncio.sleep(0.9)

    loop = asyncio.get_running_loop()
    async with (
        serve_raw(never_answer) as raw,
        Client(base_url=raw.base, timeout=None) as api,
    ):
        t0 = loop.time()
        with pytest.raises(TimeoutError, match="stall_timeout"):
            async with api.stream("POST", "/", content=upload(), stall_timeout=0.5):
                pass
        # The first chunk goes out at once; the 0.9 s gap after it is cut.
        assert_on_time(loop.time() - t0, 0.5)
