"""Large uploads: the body-read wait loops of `body()` and `stream()`.

A request body that is still arriving when the handler reads it takes the
wait loop of `RequestExchange.read` (`c.req.body()`) or `.stream`: unpause
the connection (or send the stream's WINDOW_UPDATE), then wait for more.
This measures that loop end to end, best of N, in ms per request:

- `net_*`: the client's network `Transport` against a server on loopback
  in the same event loop, HTTP/1.1 and cleartext HTTP/2.
- `mem_*`: `AppTransport`, the in-memory pair, HTTP/1.1 and HTTP/2.

    uv run python benchmarks/server/large_upload.py          # all cases
    uv run python benchmarks/server/large_upload.py net_h2   # by prefix

Numbers compare two builds on one machine, not machines.
"""

from __future__ import annotations

import asyncio
import sys
import time

import stario  # noqa: F401  (package init before the extensions)
from stario import App, Client, Context, Route, Transport, Writer
from stario.http.client import AppTransport
from stario.http.compression import CompressionConfig
from stario.http.config import RequestPolicy
from stario.telemetry.noop import NoOpTracer
from stario_cython.protocol import Connections, HttpProtocol

SIZE = 3 * 1024 * 1024
N = 30
REPEAT = 5


async def body(c: Context, w: Writer) -> None:
    w.text(str(len(await c.req.body())))


async def stream(c: Context, w: Writer) -> None:
    n = 0
    async for piece in c.req.stream():
        n += len(piece)
    w.text(str(n))


def make_app() -> App:
    app = App()
    app.add(Route("POST /body"), body)
    app.add(Route("POST /stream"), stream)
    return app


async def timed(api: Client, path: str, payload: bytes) -> float:
    r = await api.post(path, content=payload)  # warm: the connection, imports
    assert r.text == str(len(payload)), r.text
    best = float("inf")
    for _ in range(REPEAT):
        t0 = time.perf_counter()
        for _ in range(N):
            r = await api.post(path, content=payload)
        best = min(best, (time.perf_counter() - t0) / N)
        assert r.text == str(len(payload)), r.text
    return best * 1000


async def main(only: str | None) -> None:
    loop = asyncio.get_running_loop()
    app = make_app()
    payload = b"u" * SIZE
    connections = Connections()

    def factory() -> HttpProtocol:
        return HttpProtocol(
            loop,
            app,
            NoOpTracer(),
            CompressionConfig(),
            connections,
            max_body_bytes=64 * 1024 * 1024,
        )

    server = await loop.create_server(factory, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    print(f"{sys.version.split()[0]} GIL={'on' if sys._is_gil_enabled() else 'off'}")
    print(f"{'case':<22} {'ms/req':>8} {'MB/s':>8}")
    try:
        for http2 in (False, True):
            proto = "h2" if http2 else "h1"
            clients = {
                "net": lambda http2=http2: Client(
                    base_url=base,
                    transport=Transport(cleartext_http2=http2),
                    timeout=10,
                ),
                "mem": lambda http2=http2: Client(
                    base_url="http://app",
                    transport=AppTransport(
                        app,
                        http2=http2,
                        requests=RequestPolicy(max_body_bytes=64 << 20),
                    ),
                    timeout=10,
                ),
            }
            for kind, make in clients.items():
                for path in ("/body", "/stream"):
                    name = f"{kind}_{proto}_{path[1:]}"
                    if only and not name.startswith(only):
                        continue
                    async with make() as api:
                        try:
                            ms = await timed(api, path, payload)
                        except TimeoutError:  # before 5.11.2: mem_h2_body hung
                            print(f"{name:<22} {'hangs':>8}")
                            continue
                    print(f"{name:<22} {ms:>8.3f} {SIZE / ms / 1000:>8.0f}")
    finally:
        server.close()
        await server.wait_closed()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else None))
