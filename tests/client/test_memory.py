"""Budget 3 of docs/client-design.md, section 8: what a connection and a stream cost.

A Stario server runs in its own process (one cleartext listener, one TLS
listener), so only the client's memory is measured. Each number comes from a
fresh client process: the resident memory (RSS) it gains for K idle
connections (one `Client` each, one request done) or K open HTTP/2 streams
on one connection, divided by K. Compression is off on the server, so a
stream holds no decoder (a zstd decoder adds about 100 KB to a stream).

Measured on 9 December 2026 (Apple M1, 16 KiB pages, CPython 3.14; 3.14t
within a few KB), K = 32, per item:

| Item | Before stage 5 | Now |
| --- | ---: | ---: |
| Idle HTTP/1.1 connection, cleartext | 1 KB | 2-4 KB |
| Idle HTTP/2 connection, cleartext | 24 KB | 23-28 KB |
| Idle HTTP/1.1 connection, TLS | 323 KB | 324 KB |
| Idle HTTP/2 connection, TLS | 346 KB | 349 KB |
| Open HTTP/2 stream | 1-4 KB | 2-3 KB |

256 KiB of a TLS connection is the zero-filled read buffer of asyncio's TLS
layer, which the client uses as it is (design, section 8). The rest
of a TLS connection is OpenSSL's own state and buffers; of an HTTP/2
connection, the nghttp2 session. A page is 16 KiB here, so a number below
1 KB per item is inside the noise. The ceilings are these numbers with a
margin for page size, allocator, Python version and a loaded machine.
`STARIO_PRINT_MEMORY=1` prints the numbers. RSS is read from `/proc` on
Linux and `ps` on macOS; elsewhere these skip.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from typing import Any

import pytest

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith(("linux", "darwin")), reason="reads RSS"
)

FREE_THREADED = not getattr(sys, "_is_gil_enabled", lambda: True)()
# Cleartext and stream items are only a few KB each, so larger K amortizes
# O(1) allocator page-rollover overhead (notably mimalloc 64 KiB pages on
# Linux free-threaded builds) without exceeding small `ulimit -n` defaults.
ITEMS = {
    "h1 cleartext": 96,
    "h2 cleartext": 64,
    "h1 tls": 32,
    "h2 tls": 32,
    "stream h2 tls": 32,
}

_SERVER = r"""
import asyncio
from stario import App, Route, Span, serve

async def json_endpoint(c, w):
    w.json({"id": 42, "ok": True})

async def hold(c, w):
    w.headers.set("content-type", "text/event-stream")
    w.write_headers(200)
    w.write(b"data: open\n\n")
    async with c.alive():
        await asyncio.sleep(3600)

async def bootstrap(app: App, span: Span):
    app.add(Route("GET /json"), json_endpoint)
    app.add(Route("GET /hold"), hold)
    yield

asyncio.run(serve(bootstrap))
"""

_CHILD = r"""
import asyncio, gc, json, os, subprocess, sys

def rss():
    if sys.platform.startswith("linux"):
        with open("/proc/self/statm") as f:
            return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    out = subprocess.check_output(["ps", "-o", "rss=", "-p", str(os.getpid())])
    return int(out) * 1024

mode, base, ca, k = sys.argv[1], sys.argv[2], sys.argv[3] or None, int(sys.argv[4])
from stario import Client, Transport
from stario.http.client import tls_context

http2 = "h2" in mode
modules = set(sys.modules)

def make():
    tls = tls_context(cafile=ca, http2=http2) if ca else None
    prior = http2 and base.startswith("http:")
    transport = Transport(tls=tls, http2=http2, cleartext_http2=prior)
    return Client(base_url=base, transport=transport)

async def settle():
    gc.collect()
    await asyncio.sleep(0.2)
    gc.collect()

async def main():
    warm = make()
    await warm.__aenter__()
    response = await warm.get("/json")
    assert response.status_code == 200
    first_request_imports = sorted(set(sys.modules) - modules)
    clients = [] if mode.startswith("stream") else [make() for _ in range(k)]
    for client in clients:
        await client.__aenter__()
    blocks = []
    await settle()
    before = rss()
    if mode.startswith("stream"):
        for _ in range(k):
            block = warm.stream("GET", "/hold")
            response = await block.__aenter__()
            assert response.http_version == "HTTP/2", response.http_version
            async for _ in response.iter_events():
                break
            blocks.append(block)
    else:
        for client in clients:
            response = await client.get("/json")
            assert response.status_code == 200
            assert (response.http_version == "HTTP/2") == http2
    await settle()
    after = rss()
    print(json.dumps({"kb": (after - before) / 1024 / k, "imports": first_request_imports}))
    for block in blocks:
        await block.__aexit__(None, None, None)
    for client in clients:
        await client.__aexit__(None, None, None)
    await warm.__aexit__(None, None, None)

asyncio.run(main())
"""


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="module")
def servers(certs: Any) -> Iterator[dict[str, str]]:
    """A Stario server process for each of cleartext and TLS; their base URLs."""
    procs, bases = [], {}
    try:
        for tls in (False, True):
            port = _free_port()
            env = {
                **os.environ,
                "STARIO_HOST": "127.0.0.1",
                "STARIO_PORT": str(port),
                "STARIO_TRACER": "noop",
                "STARIO_THREADS": "1",
                "STARIO_COMPRESS_GZIP_LEVEL": "-1",
                "STARIO_COMPRESS_ZSTD_LEVEL": "-1",
                "STARIO_COMPRESS_BROTLI_LEVEL": "-1",
            }
            if tls:
                env["STARIO_SSL_CERTFILE"] = str(certs.path / "leaf.pem")
                env["STARIO_SSL_KEYFILE"] = str(certs.path / "leaf.key")
            procs.append(
                subprocess.Popen(
                    [sys.executable, "-c", _SERVER],
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            )
            deadline = time.monotonic() + 30
            while True:
                try:
                    socket.create_connection(("127.0.0.1", port), timeout=1).close()
                    break
                except OSError:
                    if time.monotonic() > deadline or procs[-1].poll() is not None:
                        pytest.fail("the server process did not start")
                    time.sleep(0.05)
            bases["tls" if tls else "cleartext"] = (
                f"https://localhost:{port}" if tls else f"http://127.0.0.1:{port}"
            )
        bases["ca"] = str(certs.ca)
        yield bases
    finally:
        for proc in procs:
            proc.terminate()
            proc.wait(10)


def _per_item(servers: dict[str, str], mode: str, rounds: int = 3) -> dict:
    """Median over `rounds` fresh processes of the RSS one item adds, in KB."""
    tls = "tls" in mode
    base = servers["tls" if tls else "cleartext"]
    count = ITEMS[mode]
    runs = []
    for _ in range(rounds):
        done = subprocess.run(
            [
                sys.executable,
                "-c",
                _CHILD,
                mode,
                base,
                servers["ca"] if tls else "",
                str(count),
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert done.returncode == 0, done.stderr
        runs.append(json.loads(done.stdout.strip().splitlines()[-1]))
    runs.sort(key=lambda run: run["kb"])
    middle = dict(runs[len(runs) // 2])
    middle["rounds"] = [round(run["kb"], 1) for run in runs]
    if os.environ.get("STARIO_PRINT_MEMORY"):
        print(f"\n{mode}: {middle['kb']:.1f} KB per item (rounds: {middle['rounds']})")
    return middle


# Ceilings in KB: (GIL, free-threaded). The TLS ceilings hold asyncio's
# 256 KiB read buffer and guard what the client adds to it.
CEILINGS = {
    "h1 cleartext": (24, 32),
    "h2 cleartext": (48, 56),
    "h1 tls": (400, 430),
    "h2 tls": (430, 460),
    "stream h2 tls": (16, 20),
}


@pytest.mark.parametrize("mode", list(CEILINGS))
def test_what_an_idle_connection_and_a_stream_cost(
    servers: dict[str, str], mode: str
) -> None:
    measured = _per_item(servers, mode)
    ceiling = CEILINGS[mode][FREE_THREADED]
    assert measured["kb"] <= ceiling, (
        f"{mode}: {measured['kb']:.1f} KB > {ceiling} (rounds: {measured['rounds']})"
    )
    # A first request (a new connection, TLS, HTTP/2) imports nothing: the
    # client loads everything it needs when it is imported.
    assert measured["imports"] == [], measured["imports"]
