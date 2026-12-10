"""In-process client benchmark: the client's code paths, best-of-N cost per call.

Two parts, both with no load generator:

- **In memory.** A `Client` on `AppTransport`: every request runs the
  client's request writer, its llhttp parser or nghttp2 session, and the
  app's production `HttpProtocol` on the other end, with no socket. Cases,
  over HTTP/1.1 and HTTP/2: a small JSON body, a 50 KiB page, the page as a
  stream (`iter_bytes`), the page gzip, Brotli and zstd compressed, and 1,000
  server-sent events (`iter_events`).
- **Loopback.** The network `Transport` against `server_app.py` in a child
  process, cleartext and TLS, HTTP/1.1 and HTTP/2: JSON, the page, and
  server-sent events. This adds the pool, the deadlines on the loop's tick,
  and TLS.

    uv run python benchmarks/client/inproc.py              # all cases
    uv run python benchmarks/client/inproc.py h2_          # cases by prefix
    uv run python benchmarks/client/inproc.py --no-loopback

`scripts/pgo_train.py` runs it, so a profile-guided build trains the
client's extension too. Numbers compare two builds on one machine; they are
not for comparing machines.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

import stario  # noqa: F401  (package init before the extensions)
from stario import App, Client, Route, Transport
from stario.http.client import AppTransport, tls_context

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import server_app  # noqa: E402

N = 2000  # calls per round (events: per round of one stream)
REPEAT = 5
EVENTS = 1000


async def stream_endpoint(c, w):
    w.headers.set("content-type", "text/plain")
    w.write_headers(200)
    for start in range(0, len(server_app.PAGE), 8192):
        w.write(server_app.PAGE[start : start + 8192])
    w.end()


def build_app() -> App:
    app = App()
    app.add(Route("GET /json"), server_app.json_endpoint)
    app.add(Route("GET /page"), server_app.page)
    app.add(Route("GET /stream"), stream_endpoint)
    app.add(Route("GET /events/{n}"), server_app.events)
    return app


IDENTITY = {"accept-encoding": "identity"}


async def get_json(api: Client, headers=IDENTITY) -> None:
    response = await api.get("/json", headers=headers)
    assert response.json()["id"] == 42


async def get_page(api: Client, headers=IDENTITY) -> None:
    response = await api.get("/page", headers=headers)
    assert len(response.content) == server_app.PAGE_SIZE


async def stream_page(api: Client, headers=IDENTITY) -> None:
    n = 0
    async with api.stream("GET", "/stream", headers=headers) as response:
        async for piece in response.iter_bytes():
            n += len(piece)
    assert n == server_app.PAGE_SIZE


async def events(api: Client, headers=IDENTITY) -> None:
    n = 0
    async with api.stream("GET", f"/events/{EVENTS}", headers=headers) as response:
        async for event in response.iter_events():
            n += len(event["data"])
    assert n > 0


def coded(call, coding: str):
    headers = {"accept-encoding": coding}

    async def run(api: Client) -> None:
        await call(api, headers)

    return run


# Calls per round as a share of N (read when the cases run, so a caller
# such as scripts/pgo_train.py can change N after import); 0 means SSE_ROUNDS.
SSE_ROUNDS = 10

CASES = {
    "json": (get_json, 1.0),
    "page": (get_page, 0.5),
    "stream": (stream_page, 0.5),
    "page_gzip": (coded(get_page, "gzip"), 0.25),
    "page_br": (coded(get_page, "br"), 0.25),
    "page_zstd": (coded(get_page, "zstd"), 0.25),
    "sse": (events, 0),
    "sse_zstd": (coded(events, "zstd"), 0),
}

LOOPBACK_CASES = {
    "json": (get_json, 1.0),
    "page": (get_page, 0.5),
    "sse": (events, 0),
}



def calls(share: float) -> int:
    return max(1, int(N * share)) if share else SSE_ROUNDS


async def best_of(api: Client, call, n: int) -> float:
    """Best µs per call (per event for the event cases) over REPEAT rounds."""
    await call(api)  # warm: connections, imports, codec pools
    best = float("inf")
    for _ in range(REPEAT):
        t0 = time.perf_counter_ns()
        for _ in range(n):
            await call(api)
        best = min(best, (time.perf_counter_ns() - t0) / n)
    return best / 1000


def show(name: str, us: float, per: str = "µs/call") -> None:
    print(f"{name:<28}{us:>10.2f}  {per}", flush=True)


async def in_memory(only: str | None) -> None:
    app = build_app()
    for http2 in (False, True):
        prefix = "h2_" if http2 else "h1_"
        async with Client(
            base_url="http://app", transport=AppTransport(app, http2=http2)
        ) as api:
            for name, (call, n) in CASES.items():
                case = prefix + name
                if only is None or case.startswith(only):
                    us = await best_of(api, call, calls(n))
                    if name.startswith("sse"):
                        show(case, us * 1000 / EVENTS, "ns/event")
                    else:
                        show(case, us)


async def loopback(only: str | None) -> None:
    import bench

    with tempfile.TemporaryDirectory(prefix="client-inproc-") as tmp:
        tmpdir = Path(tmp)
        # The TLS cases need the `openssl` command for a throwaway certificate.
        has_openssl = shutil.which("openssl") is not None
        cert, key = bench.make_certificate(tmpdir) if has_openssl else (tmpdir, tmpdir)
        if not has_openssl:
            print("(no openssl command: the TLS loopback cases are skipped)")
        for tls in (False, True) if has_openssl else (False,):
            # In this process group: a PGO training run that times out
            # kills the group, server included.
            proc, port = bench.start_server(
                (cert, key) if tls else None, tmpdir / "server.log", new_session=False
            )
            try:
                base = (
                    f"https://localhost:{port}" if tls else f"http://127.0.0.1:{port}"
                )
                for http2 in (False, True):
                    transport = Transport(
                        tls=tls_context(cafile=cert, http2=http2) if tls else None,
                        http2=http2,
                        cleartext_http2=http2 and not tls,
                    )
                    prefix = f"net_{'tls' if tls else 'tcp'}_{'h2' if http2 else 'h1'}_"
                    async with Client(base_url=base, transport=transport) as api:
                        for name, (call, n) in LOOPBACK_CASES.items():
                            case = prefix + name
                            if only is None or case.startswith(only):
                                us = await best_of(api, call, calls(n / 2))
                                if name == "sse":
                                    show(case, us * 1000 / EVENTS, "ns/event")
                                else:
                                    show(case, us)
            finally:
                bench.stop_server(proc)


async def main(only: str | None, net: bool = True) -> None:
    print(f"{'case':<28}{'cost':>10}")
    await in_memory(only)
    if net:
        await loopback(only)


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    case = args[0] if args else None
    net = "--no-loopback" not in sys.argv
    os.environ.setdefault("STARIO_TRACER", "noop")
    try:
        import uvloop
    except ImportError:
        asyncio.run(main(case, net))
        print("(asyncio)")
    else:
        uvloop.run(main(case, net))
        print("(uvloop)")
