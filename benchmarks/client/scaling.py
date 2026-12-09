"""Does one shared `Client` scale with the event loops that call it?

Backs stage 4 of docs/client-plan.md and section 7 of docs/client-design.md:
N loops in N threads calling out through one client must do close to N times
the work of one. Run it on a free-threaded build:

    .venv-ft/bin/python benchmarks/client/scaling.py
    .venv-ft/bin/python benchmarks/client/scaling.py --loops 1,2,4 --protocols h2 --tls

What it measures, for each protocol and each number of loops N:

- `shared`: one `Client` built on the main thread before the loops start
  (`shared=True`, the rule for a client that several loops call), called by
  every loop at once.
- `own`: every loop builds its own `Client` on its own thread, so no client
  object is shared; only the module-level state is.
- `procs`: N processes with one loop each: nothing is shared inside a
  process. The machine (performance and efficiency cores, the servers on
  the same cores, the kernel's loopback) limits this lane as much as the
  others, so `shared / procs` isolates what sharing in one process costs.

Loop i calls its own origin: a Stario server process of its own (one loop,
`STARIO_THREADS=1`), so the server side scales with N on any kernel (macOS
does not balance one `SO_REUSEPORT` port across listeners). The client has
no `base_url` and every loop sends absolute URLs. Each loop keeps
`--concurrency` requests in flight on `/json` for `--duration` seconds after
a short warm-up; the best of `--rounds` rounds is kept. `cpu us/req` is the
loop threads' own CPU time per request (`time.thread_time`), which leaves
the servers out.

The bar (docs/client-plan.md, stage 4): for every N, `shared` does at least
90% of the work of `procs`, and with 2 loops `shared` does at least 1.7 times
the work of 1 loop (the markup check's bar). The exit code is 1 when a bar
is missed or a response was wrong. `--micro` measures the request path
without I/O instead (no server, no kernel).
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
JSON_SIZE = 56
SHARED_BAR = 0.90
TWO_LOOP_BAR = 1.7


def gil_state() -> str:
    check = getattr(sys, "_is_gil_enabled", None)
    return "on" if check is None or check() else "off"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def make_certificate(directory: Path) -> tuple[Path, Path]:
    cert, key = directory / "cert.pem", directory / "key.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
         "-keyout", str(key), "-out", str(cert), "-subj", "/CN=localhost",
         "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1"],
        check=True, capture_output=True,
    )  # fmt: skip
    return cert, key


def start_servers(
    count: int, python: str, tls: tuple[Path, Path] | None, logs: Path
) -> list[tuple[subprocess.Popen[bytes], int]]:
    servers = []
    for i in range(count):
        port = free_port()
        env = dict(
            os.environ,
            STARIO_HOST="127.0.0.1",
            STARIO_PORT=str(port),
            STARIO_TRACER="noop",
            STARIO_THREADS="1",
            STARIO_COMPRESS_GZIP_LEVEL="-1",
            STARIO_COMPRESS_ZSTD_LEVEL="-1",
            STARIO_COMPRESS_BROTLI_LEVEL="-1",
        )
        if tls:
            env.update(STARIO_SSL_CERTFILE=str(tls[0]), STARIO_SSL_KEYFILE=str(tls[1]))
        log = (logs / f"server-{i}.log").open("w")
        proc = subprocess.Popen(
            [python, str(HERE / "server_app.py")],
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        servers.append((proc, port))
    for proc, port in servers:
        deadline = time.monotonic() + 20
        while True:
            if proc.poll() is not None:
                raise RuntimeError(f"a server exited; see {logs}")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                    break
            except OSError:
                if time.monotonic() > deadline:
                    raise RuntimeError(f"a server is not ready; see {logs}") from None
                time.sleep(0.05)
        if not tls:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/ready", timeout=5
            ) as r:
                assert r.status == 200
    return servers


def make_client(http2: bool, ca: str | None, shared: bool):
    from stario import Client
    from stario.http.client import Transport, tls_context

    extra = {}
    if shared and "shared" in inspect.signature(Client).parameters:
        extra["shared"] = True
    transport = Transport(
        tls=tls_context(cafile=ca, http2=http2) if ca else None,
        http2=http2,
        cleartext_http2=http2 and ca is None,
        **extra,
    )
    return Client(timeout=30.0, transport=transport, **extra)


class Result:
    __slots__ = ("cpu", "error", "errors", "requests")

    def __init__(self) -> None:
        self.requests = 0
        self.errors = 0
        self.cpu = 0.0
        self.error = ""


async def one_loop(
    client, url: str, result: Result, concurrency: int, duration: float,
    warmup: float, start: object,
) -> None:  # fmt: skip
    """Keep `concurrency` requests in flight; count those of the measured window.

    `start` is a `threading.Barrier` (threads) or a wall-clock time (processes).
    """
    counting = False
    stop = False

    async def worker() -> None:
        while not stop:
            try:
                response = await client.get(url)
            except Exception as exc:
                if counting:
                    result.errors += 1
                    result.error = result.error or f"{type(exc).__name__}: {exc}"
                continue
            if counting:
                if response.status_code == 200 and len(response.content) == JSON_SIZE:
                    result.requests += 1
                else:
                    result.errors += 1
                    result.error = result.error or f"status {response.status_code}"

    tasks = [asyncio.create_task(worker()) for _ in range(concurrency)]
    await asyncio.sleep(warmup / 2)  # every connection is open
    if isinstance(start, threading.Barrier):
        await asyncio.to_thread(start.wait)
    else:
        await asyncio.sleep(max(0.0, float(start) - time.time()))  # type: ignore[arg-type]
    await asyncio.sleep(warmup / 2)
    counting = True
    cpu0 = time.thread_time()
    await asyncio.sleep(duration)
    counting = False
    result.cpu = time.thread_time() - cpu0
    stop = True
    await asyncio.gather(*tasks)


def run_round(
    urls: list[str],
    http2: bool,
    ca: str | None,
    mode: str,
    concurrency: int,
    duration: float,
    warmup: float,
) -> tuple[float, float, int, str]:
    """(requests per second, client CPU microseconds per request, errors, first error)."""
    n = len(urls)
    results = [Result() for _ in range(n)]
    if mode == "procs":
        start_at = time.time() + 1.0 + 0.1 * n
        children = [
            subprocess.Popen(
                [
                    sys.executable,
                    __file__,
                    "--child",
                    url,
                    "--concurrency",
                    str(concurrency),
                    "--duration",
                    str(duration),
                    "--warmup",
                    str(warmup),
                    "--start-at",
                    str(start_at),
                    "--protocols",
                    "h2" if http2 else "h1",
                ]
                + (["--ca", ca] if ca else []),
                stdout=subprocess.PIPE,
                text=True,
            )
            for url in urls
        ]
        for child, result in zip(children, results, strict=True):
            out, _ = child.communicate()
            requests, errors, cpu, *error = out.strip().split(" ", 3)
            result.requests, result.errors, result.cpu = (
                int(requests),
                int(errors),
                float(cpu),
            )
            result.error = error[0] if error else ""
    else:
        shared = make_client(http2, ca, shared=True) if mode == "shared" else None
        ready = threading.Barrier(n + 1)

        def body(i: int) -> None:
            async def run() -> None:
                client = shared if shared is not None else make_client(http2, ca, False)
                await one_loop(
                    client, urls[i], results[i], concurrency, duration, warmup, ready
                )
                if shared is None:
                    await client.aclose()

            asyncio.run(run())

        threads = [threading.Thread(target=body, args=(i,)) for i in range(n)]
        for thread in threads:
            thread.start()
        ready.wait()
        for thread in threads:
            thread.join()
        if shared is not None:
            asyncio.run(shared.aclose())
    total = sum(r.requests for r in results)
    errors = sum(r.errors for r in results)
    cpu = sum(r.cpu for r in results)
    first = next((r.error for r in results if r.error), "")
    return total / duration, (cpu / total * 1e6 if total else 0.0), errors, first


def child(p: argparse.Namespace) -> int:
    """One loop in its own process (the `procs` mode)."""
    result = Result()

    async def run() -> None:
        client = make_client(p.protocols == "h2", p.ca, False)
        await one_loop(
            client, p.child, result, p.concurrency, p.duration, p.warmup, p.start_at
        )
        await client.aclose()

    asyncio.run(run())
    print(result.requests, result.errors, result.cpu, result.error.replace("\n", " "))
    return 0


async def _canned(request):  # a transport that answers at once, in memory
    from stario.http.client import Response
    from stario.http.headers import Headers

    return Response(200, Headers(), request=request, content=b"{}")


def micro(loops: list[int], rounds: int, calls: int = 20_000) -> None:
    """The request path without I/O, in ns per call (median thread).

    - `build`: `client.build_request(...)` and the loop's transport state, as
      every request does before it touches a socket (policy, base URL,
      default headers, user agent, the state lookup).
    - `request`: `await client.request(...)` through the client's async path
      (redirect loop, cookies, deadline, body) to a transport that answers
      at once in memory: the coroutines on the way hold the client.

    Three clients: `own` (one per loop, made on that loop's thread), `mortal`
    (one shared client, an ordinary object, as before stage 4) and
    `immortal` (one shared client with `shared=True`). No server, no kernel:
    what is left is the CPU work and the shared objects it touches.
    """
    from stario import Client

    can_share = "shared" in inspect.signature(Client).parameters

    def make(shared: bool, canned: bool = False):
        extra = {"shared": shared} if can_share else {}
        if canned:
            extra["transport"] = _canned
        return Client(
            base_url="http://127.0.0.1:9/api", headers={"x-api-key": "key"}, **extra
        )

    def run(n: int, kind: str, part: str) -> float:
        out: list[float] = []
        barrier = threading.Barrier(n)
        canned = part == "request"
        shared = None if kind == "own" else make(kind == "immortal", canned)

        def body() -> None:
            async def go() -> None:
                client = shared if shared is not None else make(False, canned)
                if canned:
                    for _ in range(2000):
                        await client.request("GET", "/json")
                    barrier.wait()
                    t0 = time.perf_counter_ns()
                    for _ in range(calls):
                        await client.request("GET", "/json")
                else:
                    transport = client.transport
                    for _ in range(2000):
                        client.build_request("GET", "/json")
                        transport._state()
                    barrier.wait()
                    t0 = time.perf_counter_ns()
                    for _ in range(calls):
                        client.build_request("GET", "/json")
                        transport._state()
                out.append((time.perf_counter_ns() - t0) / calls)

            asyncio.run(go())

        threads = [threading.Thread(target=body) for _ in range(n)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        return sorted(out)[len(out) // 2]

    kinds = ["own", "mortal", "immortal"] if can_share else ["own", "mortal"]
    for part in ("build", "request"):
        print(
            f"\n{part}: request path without I/O, ns per call (median thread, best of {rounds})"
        )
        print("      loops" + "".join(f"{k:>12}" for k in kinds))
        for n in loops:
            cells = [min(run(n, k, part) for _ in range(rounds)) for k in kinds]
            print(f"      {n:5}" + "".join(f"{c:12,.0f}" for c in cells), flush=True)


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--loops", default="1,2,4,8")
    ap.add_argument("--protocols", default="h1,h2")
    ap.add_argument("--modes", default="procs,own,shared")
    ap.add_argument(
        "--concurrency", type=int, default=16, help="requests in flight per loop"
    )
    ap.add_argument("--duration", type=float, default=2.0)
    ap.add_argument("--warmup", type=float, default=0.5)
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--tls", action="store_true")
    ap.add_argument(
        "--server-python",
        default=sys.executable,
        help="interpreter for the server processes (default: this one)",
    )
    ap.add_argument(
        "--micro", action="store_true", help="only the request path without I/O"
    )
    ap.add_argument("--child", help=argparse.SUPPRESS)
    ap.add_argument("--start-at", type=float, help=argparse.SUPPRESS)
    ap.add_argument("--ca", help=argparse.SUPPRESS)
    p = ap.parse_args()
    if p.child:
        return child(p)
    loops = [int(x) for x in p.loops.split(",")]
    protocols = p.protocols.split(",")
    modes = p.modes.split(",")
    if p.micro:
        print(
            f"python {sys.version.split()[0]}, GIL {gil_state()}, {os.cpu_count()} CPUs"
        )
        micro(loops, p.rounds)
        return 0

    print(
        f"python {sys.version.split()[0]}, GIL {gil_state()}, {os.cpu_count()} CPUs; "
        f"{'https' if p.tls else 'http'}, {p.concurrency} in flight per loop, "
        f"{p.duration}s x best of {p.rounds}",
        flush=True,
    )
    failed = False
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        tls = make_certificate(tmpdir) if p.tls else None
        servers = start_servers(max(loops), p.server_python, tls, tmpdir)
        ca = str(tls[0]) if tls else None
        scheme = "https" if tls else "http"
        try:
            for proto in protocols:
                print(
                    f"\n{proto}:  loops  mode      req/s  vs 1 loop  cpu us/req  shared/procs"
                )
                rate: dict[tuple[str, int], float] = {}
                for n in loops:
                    urls = [
                        f"{scheme}://127.0.0.1:{port}/json" for _, port in servers[:n]
                    ]
                    best: dict[str, tuple[float, float]] = {
                        m: (0.0, 0.0) for m in modes
                    }
                    for _ in range(p.rounds):  # modes interleaved: same conditions
                        for mode in modes:
                            rps, cpu, errors, first = run_round(
                                urls, proto == "h2", ca, mode,
                                p.concurrency, p.duration, p.warmup,
                            )  # fmt: skip
                            if errors:
                                failed = True
                                print(f"  {errors} errors in {mode} x{n}: {first}")
                            if rps > best[mode][0]:
                                best[mode] = (rps, cpu)
                    for mode in modes:
                        rps, cpu = best[mode]
                        rate[mode, n] = rps
                        base = rate.get((mode, loops[0]), rps)
                        ratio = ""
                        if mode == "shared" and "procs" in modes:
                            share = rps / best["procs"][0]
                            ratio = f"{share:9.2f}"
                            if share < SHARED_BAR:
                                failed = True
                                ratio += "  below the bar"
                        print(
                            f"      {n:5}  {mode:6} {rps:10,.0f}  {rps / base:8.2f}x"
                            f"  {cpu:10.1f}  {ratio}",
                            flush=True,
                        )
                if loops[0] == 1 and 2 in loops and "shared" in modes:
                    two = rate["shared", 2] / rate["shared", 1]
                    verdict = "ok" if two >= TWO_LOOP_BAR else "below the bar"
                    failed = failed or two < TWO_LOOP_BAR
                    print(
                        f"      shared, 2 loops: {two:.2f}x one loop ({verdict}, bar {TWO_LOOP_BAR}x)"
                    )
        finally:
            for proc, _ in servers:
                proc.terminate()
            for proc, _ in servers:
                try:
                    proc.wait(5)
                except subprocess.TimeoutExpired:
                    proc.kill()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
