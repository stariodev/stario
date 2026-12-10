"""Client benchmark: Stario's HTTP client against httpx and aiohttp.

    uv run --with 'httpx[http2]' --with aiohttp python benchmarks/client/bench.py [--quick]

See README.md next to this file for what each number means and the fairness
rules. The Stario lanes switch themselves on once `from stario import Client`
works; until then they are listed as skipped.
"""

from __future__ import annotations

import argparse
import asyncio
import gc
import json
import os
import platform
import resource
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from lanes import Lane, all_lanes  # noqa: E402

JSON_SIZE = 56
PAGE_SIZE = 50 * 1024
EVENTS = 10_000
# Every lane parses each event to (event, data, id); the last one must be this.
LAST_EVENT = ("", '{"i":%d,"text":"hello from the benchmark"}' % (EVENTS - 1), "")
CASES = [  # (name, path, expected body size, concurrency)
    ("json c=1", "/json", JSON_SIZE, 1),
    ("json c=100", "/json", JSON_SIZE, 100),
    ("page c=1", "/page", PAGE_SIZE, 1),
    ("page c=100", "/page", PAGE_SIZE, 100),
]


# ---------------------------------------------------------------- server ----


def make_certificate(directory: Path) -> tuple[Path, Path]:
    cert, key = directory / "cert.pem", directory / "key.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
         "-keyout", str(key), "-out", str(cert), "-subj", "/CN=localhost",
         "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1"],
        check=True, capture_output=True,
    )
    return cert, key


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def stop_server(proc: subprocess.Popen) -> None:
    """Stop a server child and wait for it; kill it if it does not stop."""
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def start_server(
    tls: tuple[Path, Path] | None,
    log: Path,
    *,
    script: Path = HERE / "server_app.py",
    ready_timeout: float = 20.0,
    new_session: bool = True,
) -> tuple[subprocess.Popen, int]:
    """Start the origin as a child process and wait until it answers.

    On any failure the child is stopped before the error is raised.
    `new_session=False` keeps the child in the caller's process group, so
    killing that group (as setup.py does when a PGO training run times
    out) also kills the server.
    """
    port = free_port()
    env = dict(os.environ, STARIO_HOST="127.0.0.1", STARIO_PORT=str(port), STARIO_TRACER="noop",
               STARIO_THREADS="1", STARIO_COMPRESS_GZIP_LEVEL="-1",
               STARIO_COMPRESS_ZSTD_LEVEL="-1", STARIO_COMPRESS_BROTLI_LEVEL="-1")
    if tls:
        env.update(STARIO_SSL_CERTFILE=str(tls[0]), STARIO_SSL_KEYFILE=str(tls[1]))
    with log.open("w") as out:  # the child keeps its own copy of the handle
        proc = subprocess.Popen([sys.executable, str(script)], env=env, stdout=out,
                                stderr=subprocess.STDOUT, start_new_session=new_session)
    try:
        deadline = time.monotonic() + ready_timeout
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"server exited:\n{log.read_text()}")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                    break
            except OSError:
                time.sleep(0.1)
        else:
            raise RuntimeError(f"server not ready:\n{log.read_text()}")
        if not tls:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/ready", timeout=5) as r:
                assert r.status == 200
    except BaseException:
        stop_server(proc)
        raise
    return proc, port


# ------------------------------------------------------------- measuring ----


def pct(sorted_values: list[float], q: float) -> float:
    return sorted_values[min(len(sorted_values) - 1, int(len(sorted_values) * q))]


class Check:
    """Counts bad responses; one wrong status or size is an error, never a success."""

    def __init__(self):
        self.errors = 0
        self.first = ""

    def fail(self, what: str):
        self.errors += 1
        self.first = self.first or what


async def load(lane: Lane, path: str, size: int, conc: int, seconds: float) -> dict:
    check, latencies = Check(), []
    deadline = time.perf_counter() + seconds

    async def worker():
        while True:
            t0 = time.perf_counter()
            if t0 >= deadline:
                return
            try:
                status, n = await lane.get(path)
            except Exception as exc:
                check.fail(f"{type(exc).__name__}: {exc}")
                continue
            latencies.append(time.perf_counter() - t0)
            if status != 200 or n != size:
                check.fail(f"status {status}, {n} bytes (want 200, {size})")

    t0 = time.perf_counter()
    await asyncio.gather(*(worker() for _ in range(conc)))
    elapsed = time.perf_counter() - t0
    latencies.sort()
    return {"rps": len(latencies) / elapsed, "p50_ms": pct(latencies, 0.5) * 1e3,
            "p99_ms": pct(latencies, 0.99) * 1e3, "requests": len(latencies),
            "errors": check.errors, "error": check.first}


async def first_bytes(lane: Lane, base: str, ca: str | None, want: str, new: int, reused: int) -> dict:
    """Time to the response head. New: a fresh client per sample. Reused: one warm client."""

    async def one(path="/json"):
        dt, status, n = await lane.first_byte(path)
        if status != 200 or n != JSON_SIZE or lane.seen != want:
            raise RuntimeError(f"bad first-byte response: {status}, {n} bytes, {lane.seen}")
        return dt * 1e3

    cold = []
    for _ in range(new):
        await lane.close()
        await lane.open(base, ca)
        cold.append(await one())
    await lane.close()
    await lane.open(base, ca)
    await one()  # opens the connection
    warm = [await one() for _ in range(reused)]
    return {"new_ms": statistics.median(cold), "reused_ms": statistics.median(warm)}


async def sse(lane: Lane, reps: int) -> dict:
    rates = []
    for _ in range(reps):
        t0 = time.perf_counter()
        status, n, last = await lane.events(f"/events/{EVENTS}")
        dt = time.perf_counter() - t0
        if status != 200 or n != EVENTS or last != LAST_EVENT:
            raise RuntimeError(
                f"stream gave status {status}, {n} events, last {last!r} "
                f"(want 200, {EVENTS}, {LAST_EVENT!r})"
            )
        rates.append(n / dt)
    return {"events_per_s": statistics.median(rates)}


async def run_lane(lane: Lane, base: str, ca: str | None, want: str, p: argparse.Namespace) -> dict:
    out: dict = {}
    await lane.open(base, ca)
    try:
        for name, path, size, conc in CASES:
            await load(lane, path, size, conc, p.warmup)  # warm-up, discarded
            out[name] = await load(lane, path, size, conc, p.duration)
        out["first_byte"] = await first_bytes(lane, base, ca, want, p.ttfb_new, p.ttfb_reused)
        await sse(lane, 1)  # warm-up
        out["sse"] = await sse(lane, p.sse_reps)
    finally:
        await lane.close()
    return out


# ---------------------------------------------------------------- memory ----


def rss_mb() -> float:
    """Current resident size of this process in MB."""
    if sys.platform == "linux":
        with open("/proc/self/statm") as f:
            return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1e6
    return int(subprocess.check_output(["ps", "-o", "rss=", "-p", str(os.getpid())])) / 1e3


def peak_rss_mb() -> float:
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (1e6 if sys.platform == "darwin" else 1e3)


async def settle():
    await asyncio.sleep(0.3)
    gc.collect()


def child_memory(lane_name: str, base: str, ca: str | None, streams: int) -> dict:
    """Runs in a fresh process: plain asyncio, nothing else loaded."""
    import asyncio  # noqa: F401
    import ssl  # noqa: F401

    out = {"after_stdlib_mb": rss_mb(), "peak_stdlib_mb": peak_rss_mb()}
    if lane_name == "bare":
        return out
    lane = next(x for x in all_lanes() if x.name == lane_name)
    assert lane.available() is None
    out["after_import_mb"], out["peak_import_mb"] = rss_mb(), peak_rss_mb()
    want = "h2" if lane.http2 else "h1"

    async def go():
        # A first client warms the library (lazy imports, first-use caches) and
        # stays open, so the connection measured next cannot reuse its memory.
        warm = next(x for x in all_lanes() if x.name == lane_name)
        await warm.open(base, ca)
        status, n = await warm.get("/json")
        assert (status, n) == (200, JSON_SIZE), (status, n)
        await settle()
        await lane.open(base, ca)
        await settle()
        before = rss_mb()
        status, n = await lane.get("/json")
        assert (status, n) == (200, JSON_SIZE), (status, n)
        await settle()
        one = rss_mb()
        closers = await asyncio.gather(*(lane.hold("/hold") for _ in range(streams)))
        assert lane.seen == want, lane.seen
        await settle()
        many = rss_mb()
        out["idle_connection_mb"] = one - before
        out["streams_mb"] = many - one
        out["streams"] = streams
        out["peak_end_mb"] = peak_rss_mb()
        for close in closers:
            await close()
        await lane.close()
        await warm.close()

    asyncio.run(go())
    return out


def memory_run(lane_name: str, base: str, ca: str | None, streams: int) -> dict:
    cmd = [sys.executable, str(HERE / "bench.py"), "--child-memory", lane_name, "--base", base,
           "--streams", str(streams)] + (["--ca", ca] if ca else [])
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if r.returncode:
        raise RuntimeError(f"memory child failed for {lane_name}:\n{r.stderr[-2000:]}")
    return json.loads(r.stdout.strip().splitlines()[-1])


# ---------------------------------------------------------------- report ----


def med(values):
    return statistics.median(values)


def spread(values) -> float:
    """(max - min) / median, in percent: how far the rounds disagree."""
    m = med(values)
    return (max(values) - min(values)) / m * 100 if m else 0.0


def machine() -> dict:
    cpu = ""
    try:
        if sys.platform == "darwin":
            cpu = subprocess.check_output(["sysctl", "-n", "machdep.cpu.brand_string"], text=True).strip()
        else:
            cpu = next(l.split(":", 1)[1].strip() for l in open("/proc/cpuinfo") if l.startswith("model name"))
    except Exception:
        pass
    return {"platform": platform.platform(), "cpu": cpu, "cores": os.cpu_count(),
            "python": sys.version.split()[0], "implementation": platform.python_implementation(),
            "gil_enabled": getattr(sys, "_is_gil_enabled", lambda: True)()}


def versions(lanes: list[Lane]) -> dict:
    out = {}
    for lane in lanes:
        if lane.available() is None:
            out[lane.package] = lane.version()
    for extra in ("h2", "httpcore", "uvloop", "stario"):
        try:
            import importlib.metadata as md

            out.setdefault(extra, md.version(extra))
        except Exception:
            pass
    return out


def table(headers: list[str], rows: list[list[str]]) -> str:
    lines = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    lines += ["| " + " | ".join(r) + " |" for r in rows]
    return "\n".join(lines)


def render(runs: list[dict], memory: list[dict], lanes: list[Lane], skipped: dict, meta: dict) -> str:
    names = [l.name for l in lanes if l.name not in skipped]
    out = [f"Client benchmark, {meta['scheme']}, {meta['rounds']} rounds, {meta['duration']}s per case. "
           f"Median across rounds; spread is (max-min)/median over rounds.", ""]
    rows = []
    for case, *_ in CASES:
        for n in names:
            rs = [r["lanes"][n][case] for r in runs if n in r["lanes"]]
            errs = sum(x["errors"] for x in rs)
            rps = [x["rps"] for x in rs]
            cell = f"{med(rps):,.0f}" + (f" **{errs} ERRORS**" if errs else "")
            rows.append([case, n, cell, f"{spread(rps):.0f}%", f"{med([x['p50_ms'] for x in rs]):.2f}",
                         f"{med([x['p99_ms'] for x in rs]):.2f}"])
    out += ["### Requests per second and latency", "",
            table(["case", "lane", "req/s", "spread", "p50 ms", "p99 ms"], rows), ""]
    rows = []
    for n in names:
        rs = [r["lanes"][n]["first_byte"] for r in runs if n in r["lanes"]]
        rows.append([n, f"{med([x['new_ms'] for x in rs]):.2f}", f"{spread([x['new_ms'] for x in rs]):.0f}%",
                     f"{med([x['reused_ms'] for x in rs]):.3f}", f"{spread([x['reused_ms'] for x in rs]):.0f}%"])
    out += ["### Time to first byte (response head, /json)", "",
            table(["lane", "new connection ms", "spread", "reused ms", "spread"], rows), ""]
    rows = []
    for n in names:
        rs = [r["lanes"][n]["sse"]["events_per_s"] for r in runs if n in r["lanes"]]
        rows.append([n, f"{med(rs):,.0f}", f"{spread(rs):.0f}%"])
    out += [f"### Server-sent events ({EVENTS:,} events in one stream)", "",
            table(["lane", "events/s", "spread"], rows), ""]
    if memory:
        rows = []
        bare = med([m["bare"]["peak_stdlib_mb"] for m in memory if "bare" in m] or [0])
        for n in names:
            ms = [m[n] for m in memory if n in m]
            if not ms:
                continue
            peak = med([x["peak_import_mb"] for x in ms])
            streams = ms[0]["streams"]
            rows.append([n, f"{peak:.1f}", f"{peak - bare:+.1f}",
                         f"{med([x['idle_connection_mb'] for x in ms]):+.2f}",
                         f"{med([x['streams_mb'] for x in ms]):+.1f}",
                         f"{med([x['streams_mb'] for x in ms]) / streams * 1000:.0f}"])
        out += [f"### Memory (MB of RSS; fresh process per lane; bare asyncio+ssl process peaks at {bare:.1f})", "",
                table(["lane", "peak after import", "import over bare", "+1 idle connection",
                       f"+{streams} streams", "KB per stream"], rows), ""]
    for n, why in skipped.items():
        out.append(f"Skipped: **{n}**: {why}")
    return "\n".join(out)


# ------------------------------------------------------------------ main ----


def run_loop(coro):
    try:
        import uvloop

        return uvloop.run(coro)
    except ImportError:
        return asyncio.run(coro)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--quick", action="store_true", help="short run for a smoke test, numbers are not trustworthy")
    ap.add_argument("--rounds", type=int)
    ap.add_argument("--duration", type=float, help="seconds per load case and round")
    ap.add_argument("--cleartext", action="store_true", help="use http:// (h2 by prior knowledge) instead of TLS")
    ap.add_argument("--lanes", help="comma-separated lane names to run, e.g. 'httpx h1,aiohttp h1'")
    ap.add_argument("--no-memory", action="store_true")
    ap.add_argument("--json", help="path of the JSON file with every run (default: bench-<time>.json)")
    ap.add_argument("--streams", type=int, default=100)
    ap.add_argument("--child-memory", help=argparse.SUPPRESS)
    ap.add_argument("--base", help=argparse.SUPPRESS)
    ap.add_argument("--ca", help=argparse.SUPPRESS)
    p = ap.parse_args()

    if p.child_memory:
        print(json.dumps(child_memory(p.child_memory, p.base, p.ca, p.streams)))
        return

    q = p.quick
    p.rounds = p.rounds or (2 if q else 5)
    p.duration = p.duration or (0.5 if q else 3.0)
    p.warmup = 0.3 if q else 1.0
    p.ttfb_new, p.ttfb_reused = (10, 30) if q else (30, 200)
    p.sse_reps = 1 if q else 3
    mem_rounds = 1 if q else 3
    if q:
        p.streams = min(p.streams, 100)

    lanes = all_lanes()
    if p.lanes:
        wanted = {x.strip() for x in p.lanes.split(",")}
        lanes = [l for l in lanes if l.name in wanted]
    skipped = {l.name: why for l in lanes if (why := l.available())}
    if p.cleartext:  # aiohttp and HTTP/1.1 lanes work as usual; h2 is prior knowledge
        pass
    active = [l for l in lanes if l.name not in skipped]
    for name, why in skipped.items():
        print(f"skipping {name}: {why}", file=sys.stderr)
    if not active:
        sys.exit("no lane can run")

    with tempfile.TemporaryDirectory(prefix="client-bench-") as tmp:
        tmpdir = Path(tmp)
        cert, key = make_certificate(tmpdir)
        proc, port = start_server(None if p.cleartext else (cert, key), tmpdir / "server.log")
        scheme = "http" if p.cleartext else "https"
        base = f"{scheme}://localhost:{port}" if scheme == "https" else f"http://127.0.0.1:{port}"
        ca = None if p.cleartext else str(cert)
        meta = {"scheme": scheme, "rounds": p.rounds, "duration": p.duration, "quick": q}
        runs, memory = [], []
        try:
            for rnd in range(p.rounds):
                order = active[rnd % len(active):] + active[:rnd % len(active)]
                result = {"round": rnd, "order": [l.name for l in order], "lanes": {}}
                for lane in order:
                    print(f"round {rnd + 1}/{p.rounds}: {lane.name}", file=sys.stderr, flush=True)
                    want = "h2" if lane.http2 else "h1"
                    result["lanes"][lane.name] = run_loop(run_lane(lane, base, ca, want, p))
                runs.append(result)
            if not p.no_memory:
                for rnd in range(mem_rounds):
                    order = ["bare"] + [l.name for l in active]
                    k = rnd % len(active)
                    order = ["bare"] + [l.name for l in active[k:] + active[:k]]
                    res = {}
                    for n in order:
                        print(f"memory {rnd + 1}/{mem_rounds}: {n}", file=sys.stderr, flush=True)
                        res[n] = memory_run(n, base, ca, p.streams)
                    memory.append(res)
        finally:
            stop_server(proc)

    bad = [(n, c, r["error"]) for res in runs for n, ls in res["lanes"].items()
           for c, r in ls.items() if isinstance(r, dict) and r.get("errors")]
    report = {"when": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "args": {k: v for k, v in vars(p).items()},
              "machine": machine(), "versions": versions(lanes), "skipped": skipped,
              "runs": runs, "memory": memory}
    path = Path(p.json or f"bench-{time.strftime('%Y%m%d-%H%M%S')}.json")
    path.write_text(json.dumps(report, indent=2))
    print(render(runs, memory, lanes, skipped, meta))
    print(f"\nMachine: {report['machine']}\nVersions: {report['versions']}\nJSON: {path}")
    if bad:
        print(f"\nWARNING: {len(bad)} cases had errors, first: {bad[0]}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
