"""Large request bodies and long responses against a real `serve()`.

A stress run, not a speed test: it starts `serve()` in a subprocess (one
cleartext and one TLS listener), drives it with Stario's own client and with
`curl`, and checks every byte. Each case records pass/fail, wall time,
throughput, the server's peak RSS and CPU time, and the tasks and file
descriptors the server still holds after the case.

Transports: HTTP/1.1, HTTP/1.1 over TLS, HTTP/2 over TLS (ALPN), and
cleartext HTTP/2 (prior knowledge). Clients: `stario.Client` and `curl`.
Groups (`--only` takes a comma list):

- `integrity`: raw bodies of 0 B to 100 MiB through `body()` and `stream()`.
- `encodings`: JSON, multipart (`read_form`, 100 MiB file too), urlencoded.
- `patterns`: sleep before `body()`/`stream()`, read part then answer,
  413/400 without reading; a small request follows on the same connection.
- `senders`: slow (64 KiB every 50 ms), chunked, client aborts mid-body,
  bodies over the limit.
- `concurrency`: 50 x 5 MiB uploads on one HTTP/2 connection and on 50
  connections, with the p99 of small requests while they run.
- `responses`: 100 MiB downloads (fast and slow reader), 100 000 SSE
  events, slow SSE readers that leave, disconnects mid-download, clients
  that reset mid-stream (HTTP/1.1), an LLM-like handler (many small writes
  after or during a large body), HTTP/2 streams downloading at once.

Compare two builds by giving one `--server label=python` for each. The
python runs the server half of this file, so it imports the Stario it has
installed (a checkout's `.venv`, or a venv with a release from PyPI). The
driver needs psutil and `openssl`:

    uv run --with psutil python benchmarks/server/body_stress.py \\
        --server fix=.venv/bin/python --server rel=/tmp/rel/bin/python \\
        --out /tmp/stress.json
    uv run python benchmarks/server/body_stress.py --report /tmp/stress.json

`--loop uvloop` runs the servers on uvloop (each python needs it).

A spin shows as server CPU close to the wall time of a slow case; a leak as
a positive `tasks`/`fds` after the case settles.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import os
import random
import signal
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

KiB = 1024
MiB = 1024 * KiB
LIMIT = 256 * MiB  # the app's body limit for upload routes
SMALL_LIMIT = 1 * MiB  # /limited and /limited-stream
SIZES = [
    0, 1, 65535, 65536, MiB - 1, MiB, MiB + 1, 2 * MiB + 1, 3 * MiB, 10 * MiB, 100 * MiB,
]
ENC_SIZES = [1, 65536, MiB + 1, 3 * MiB, 10 * MiB]
PATTERN_SIZES = [MiB + 1, 3 * MiB, 10 * MiB]
BLOCK_SEED = 7
SSE_EVENTS = 100_000
LLM_TOKENS = 5000
CASE_TIMEOUT = 240.0


def block() -> bytes:
    return random.Random(BLOCK_SEED).randbytes(MiB)


# ---------------------------------------------------------------------------
# Server half: runs under the interpreter being tested.
# ---------------------------------------------------------------------------


def server_main(port: int, tls_port: int, cert: str, key: str, loop: str) -> None:
    import resource

    import stario
    from stario import App, Context, Route, Span, Writer, serve
    from stario.forms import read_form
    from stario.http.config import RequestPolicy, ServerConfig

    stats: dict[str, int] = {"in_flight": 0, "handled": 0, "disconnects": 0}
    data = block()

    def tracked(fn: Callable[[Context, Writer], Awaitable[None]]):
        async def handler(c: Context, w: Writer) -> None:
            stats["in_flight"] += 1
            try:
                await fn(c, w)
            except BaseException as exc:
                name = "exc_" + type(exc).__name__
                stats[name] = stats.get(name, 0) + 1
                raise
            finally:
                stats["in_flight"] -= 1
                stats["handled"] += 1

        return handler

    def digest(w: Writer, payload: bytes, **extra: Any) -> None:
        w.json({"len": len(payload), "sha": hashlib.sha256(payload).hexdigest(), **extra})

    async def body(c: Context, w: Writer) -> None:
        digest(w, await c.req.body(max_size=LIMIT))

    async def stream(c: Context, w: Writer) -> None:
        h = hashlib.sha256()
        n = chunks = biggest = 0
        async for piece in c.req.stream(max_size=LIMIT):
            h.update(piece)
            n += len(piece)
            chunks += 1
            biggest = max(biggest, len(piece))
        w.json({"len": n, "sha": h.hexdigest(), "chunks": chunks, "max_chunk": biggest})

    def pause(c: Context) -> float:
        return float(c.req.query.get("s", "0.3"))

    async def sleep_body(c: Context, w: Writer) -> None:
        await asyncio.sleep(pause(c))
        await body(c, w)

    async def sleep_stream(c: Context, w: Writer) -> None:
        await asyncio.sleep(pause(c))
        await stream(c, w)

    async def partial(c: Context, w: Writer) -> None:
        n = 0
        async for piece in c.req.stream(max_size=LIMIT):
            n += len(piece)
            break
        w.json({"read": n})

    async def early413(c: Context, w: Writer) -> None:
        w.text("too large", 413)

    async def early400(c: Context, w: Writer) -> None:
        w.text("bad request", 400)

    async def limited(c: Context, w: Writer) -> None:
        digest(w, await c.req.body(max_size=SMALL_LIMIT))

    async def limited_stream(c: Context, w: Writer) -> None:
        n = 0
        async for piece in c.req.stream(max_size=SMALL_LIMIT):
            n += len(piece)
        w.json({"len": n})

    async def json_route(c: Context, w: Writer) -> None:
        doc = json.loads(await c.req.body(max_size=LIMIT))
        digest(w, doc["blob"].encode(), name=doc["name"])

    async def form(c: Context, w: Writer) -> None:
        with await read_form(c.req, max_size=LIMIT) as f:
            upload = f.file("file")
            if upload is not None:
                digest(w, await upload.read(), name=f.get("name"))
            else:
                digest(w, (f.get("f") or "").encode(), name=f.get("name"))

    async def small(c: Context, w: Writer) -> None:
        w.text("ok")

    async def download(c: Context, w: Writer) -> None:
        n = int(c.req.query.get("n", str(MiB)))
        chunk = int(c.req.query.get("chunk", str(64 * KiB)))
        w.headers.set("content-type", "application/octet-stream")
        w.headers.set("content-length", str(n))
        w.write_headers(200)
        sent = 0
        while sent < n:
            if c.disconnected:
                stats["disconnects"] += 1
                return
            off = sent % MiB
            piece = data[off : off + min(chunk, n - sent, MiB - off)]
            w.write(piece)
            sent += len(piece)
            await w.drain()
        w.end()

    async def sse(c: Context, w: Writer) -> None:
        n = int(c.req.query.get("n", str(SSE_EVENTS)))
        w.headers.set("content-type", "text/event-stream")
        w.write_headers(200)
        for i in range(n):
            w.write(b"data: %d\n\n" % i)
            if i % 100 == 99:
                await w.drain()
                if c.disconnected:
                    stats["disconnects"] += 1
                    return
        w.end()

    async def sse_forever(c: Context, w: Writer) -> None:
        # A feed that runs until the client leaves: c.alive() ends it.
        pad = b"x" * 1000
        w.headers.set("content-type", "text/event-stream")
        w.write_headers(200)
        i = 0
        try:
            async with c.alive():
                while True:
                    w.write(b"data: %d %s\n\n" % (i, pad))
                    i += 1
                    await w.drain()
        finally:
            if c.disconnected:
                stats["disconnects"] += 1

    async def llm(c: Context, w: Writer) -> None:
        # Read a large prompt, then stream many small token writes.
        h = hashlib.sha256()
        n = 0
        async for piece in c.req.stream(max_size=LIMIT):
            h.update(piece)
            n += len(piece)
        w.headers.set("content-type", "text/event-stream")
        w.write_headers(200)
        for i in range(LLM_TOKENS):
            w.write(b"data: token %d\n\n" % i)
            await w.drain()
        w.end(b"data: done %d %s\n\n" % (n, h.hexdigest().encode()))

    async def llm_duplex(c: Context, w: Writer) -> None:
        # Tokens go out while the body is still arriving.
        h = hashlib.sha256()
        n = 0
        w.headers.set("content-type", "text/event-stream")
        w.write_headers(200)
        i = 0
        async for piece in c.req.stream(max_size=LIMIT):
            h.update(piece)
            n += len(piece)
            w.write(b"data: token %d\n\n" % i)
            i += 1
            await w.drain()
        for _ in range(LLM_TOKENS):
            w.write(b"data: token %d\n\n" % i)
            i += 1
            await w.drain()
        w.end(b"data: done %d %s\n\n" % (n, h.hexdigest().encode()))

    async def stats_route(c: Context, w: Writer) -> None:
        ru = resource.getrusage(resource.RUSAGE_SELF)
        w.json(
            {
                **stats,
                "tasks": len(asyncio.all_tasks()),
                "fds": len(os.listdir("/dev/fd")),
                "cpu": ru.ru_utime + ru.ru_stime,
                "maxrss": ru.ru_maxrss,
            }
        )

    routes = {
        "POST /body": body,
        "POST /stream": stream,
        "POST /sleep-body": sleep_body,
        "POST /sleep-stream": sleep_stream,
        "POST /partial": partial,
        "POST /early413": early413,
        "POST /early400": early400,
        "POST /limited": limited,
        "POST /limited-stream": limited_stream,
        "POST /json": json_route,
        "POST /form": form,
        "GET /small": small,
        "POST /small": small,
        "GET /download": download,
        "GET /sse": sse,
        "GET /sse-forever": sse_forever,
        "POST /llm": llm,
        "POST /llm-duplex": llm_duplex,
        "GET /stats": stats_route,
    }

    async def bootstrap(app: App, span: Span):
        for pattern, fn in routes.items():
            app.add(Route(pattern), tracked(fn))
        yield

    policy = RequestPolicy(max_body_bytes=LIMIT, body_timeout=30.0)
    common = {"host": "127.0.0.1", "requests": policy, "graceful_shutdown_timeout": 0.5}
    plain = ServerConfig(port=port, **common)
    tls = ServerConfig(port=tls_port, ssl_certfile=cert, ssl_keyfile=key, **common)
    print(
        json.dumps(
            {
                "stario": getattr(stario, "__version__", "?"),
                "file": stario.__file__,
                "python": sys.version.split()[0],
                "gil": sys._is_gil_enabled(),
                "loop": loop,
            }
        ),
        flush=True,
    )

    async def main() -> None:
        await asyncio.gather(serve(bootstrap, config=plain), serve(bootstrap, config=tls))

    if loop == "uvloop":
        import uvloop

        uvloop.run(main())
    elif loop == "ringloop":
        import ringloop

        ringloop.run(main())
    elif loop == "auto":
        for name in ("ringloop", "uvloop"):
            try:
                mod = __import__(name)
            except ImportError:
                continue
            if name == "ringloop" and not getattr(mod, "NATIVE", False):
                continue
            mod.run(main())
            break
        else:
            asyncio.run(main())
    else:
        asyncio.run(main())


# ---------------------------------------------------------------------------
# Driver half.
# ---------------------------------------------------------------------------


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def make_certs(work: Path) -> tuple[str, str]:
    cert, key = work / "cert.pem", work / "key.pem"
    if not cert.exists():
        subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-keyout", str(key), "-out", str(cert), "-days", "2",
                "-subj", "/CN=localhost",
                "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1",
            ],
            check=True,
            capture_output=True,
        )
    return str(cert), str(key)


class ServerProc:
    def __init__(self, label: str, python: str, work: Path, cert: str, key: str, loop: str) -> None:
        self.label = label
        self.python = python
        self.port = free_port()
        self.tls_port = free_port()
        self.log = work / f"server-{label}.log"
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME")}
        env.pop("STARIO_TRACER", None)
        with open(self.log, "wb") as log:
            self.proc = subprocess.Popen(
                [python, "-u", __file__, "--serve", str(self.port), str(self.tls_port), cert, key, loop],
                stdout=log,
                stderr=subprocess.STDOUT,
                env=env,
                cwd=work,
            )
        import psutil

        self.ps = psutil.Process(self.proc.pid)
        deadline = time.monotonic() + 30
        while True:
            try:
                self.stats()
                break
            except OSError:
                if self.proc.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError(f"server {label} did not start: {self.log.read_text()}")
                time.sleep(0.1)
        self.info = json.loads(self.log.read_text().splitlines()[0])

    def stats(self) -> dict[str, Any]:
        url = f"http://127.0.0.1:{self.port}/stats"
        with urllib.request.urlopen(url, timeout=5) as r:
            return json.loads(r.read())

    def cpu(self) -> float:
        t = self.ps.cpu_times()
        return t.user + t.system

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(5)


class Sampler:
    """Peak RSS and peak open connections of the server while a case runs."""

    def __init__(self, server: ServerProc) -> None:
        self.server = server
        self.peak = 0
        self.conns = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self) -> Sampler:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join()

    def _run(self) -> None:
        tick = 0
        while not self._stop.is_set():
            try:
                self.peak = max(self.peak, self.server.ps.memory_info().rss)
                if tick % 4 == 0:
                    n = sum(1 for c in self.server.ps.net_connections("tcp") if c.status == "ESTABLISHED")
                    self.conns = max(self.conns, n)
            except Exception:
                pass
            tick += 1
            self._stop.wait(0.025)


class Tr:
    """One transport: how Stario's client and curl reach it."""

    def __init__(self, name: str, server: ServerProc, cert: str) -> None:
        from stario import Transport
        from stario.http.client import tls_context

        self.name = name
        tls = name in ("h1tls", "h2tls")
        self.tls = tls
        self.port = server.tls_port if tls else server.port
        self.base = f"{'https' if tls else 'http'}://{'localhost' if tls else '127.0.0.1'}:{server.tls_port if tls else server.port}"
        self.h2 = name in ("h2tls", "h2c")
        self.version = "HTTP/2" if self.h2 else "HTTP/1.1"
        if name == "h1":
            self.make = lambda: Transport(http2=False)
            self.curl = ["--http1.1"]
        elif name == "h1tls":
            self.make = lambda: Transport(tls=tls_context(cafile=cert, http2=False), http2=False)
            self.curl = ["--http1.1", "-k"]
        elif name == "h2tls":
            self.make = lambda: Transport(tls=tls_context(cafile=cert))
            self.curl = ["--http2", "-k"]
        else:
            self.make = lambda: Transport(cleartext_http2=True)
            self.curl = ["--http2-prior-knowledge"]
        self.curl_version = "2" if self.h2 else "1.1"

    def client(self, **kw: Any):
        from stario import Client

        return Client(base_url=self.base, transport=self.make(), timeout=CASE_TIMEOUT, max_response_bytes=None, **kw)


class Payloads:
    def __init__(self, work: Path) -> None:
        self.work = work
        self._raw: dict[int, bytes] = {}
        self._files: dict[str, Path] = {}

    def raw(self, n: int) -> bytes:
        if n not in self._raw:
            self._raw[n] = random.Random(n).randbytes(n)
        return self._raw[n]

    def file(self, name: str, data: bytes) -> str:
        if name not in self._files:
            path = self.work / name
            if not path.exists() or path.stat().st_size != len(data):
                path.write_bytes(data)
            self._files[name] = path
        return str(self._files[name])

    def raw_file(self, n: int) -> str:
        return self.file(f"raw-{n}.bin", self.raw(n))

    def text(self, n: int) -> str:
        return base64.urlsafe_b64encode(self.raw(n * 3 // 4 + 3)).decode()[:n]

    def json_body(self, n: int) -> tuple[bytes, str]:
        blob = self.text(n)
        return json.dumps({"name": "stress", "blob": blob}).encode(), blob

    def form_body(self, n: int) -> tuple[bytes, str]:
        value = self.text(n)
        return b"name=stress&f=" + value.encode(), value

    def multipart(self, n: int) -> tuple[bytes, str]:
        b = "stressboundary7MA4YWxkTrZu0gW"
        head = (
            f"--{b}\r\ncontent-disposition: form-data; name=\"name\"\r\n\r\nstress\r\n"
            f"--{b}\r\ncontent-disposition: form-data; name=\"file\"; filename=\"blob.bin\"\r\n"
            "content-type: application/octet-stream\r\n\r\n"
        ).encode()
        return head + self.raw(n) + f"\r\n--{b}--\r\n".encode(), f"multipart/form-data; boundary={b}"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def download_sha(n: int) -> str:
    h = hashlib.sha256()
    data = block()
    while n > 0:
        h.update(data[: min(n, MiB)])
        n -= MiB
    return h.hexdigest()


class Fail(Exception):
    pass


def check(cond: bool, msg: str) -> None:
    if not cond:
        raise Fail(msg)


def check_digest(got: dict[str, Any], data: bytes | str, what: str) -> None:
    raw = data.encode() if isinstance(data, str) else data
    check(got.get("len") == len(raw) and got.get("sha") == sha(raw), f"{what}: digest mismatch {got}")


async def curl(args: list[str], timeout: float = CASE_TIMEOUT) -> tuple[int, bytes, bytes]:
    proc = await asyncio.create_subprocess_exec(
        "curl", "-sS", "--noproxy", "*", *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise
    return proc.returncode or 0, out, err


MARK = b"\n@@STRESS@@"
WOUT = "\n@@STRESS@@%{http_code} %{http_version} %{num_connects}\n"


async def curl_seq(tr: Tr, transfers: list[list[str]], extra: list[str] | None = None) -> list[tuple[int, str, int, bytes]]:
    """Run transfers in one curl, in order, on one connection where it can."""
    args: list[str] = []
    for i, t in enumerate(transfers):
        if i:
            args.append("--next")
        args += [*tr.curl, *(extra or []), "-w", WOUT, *t]
    rc, out, err = await curl(args)
    check(rc == 0, f"curl rc={rc} {err.decode(errors='replace')[-300:]}")
    # body0 MARK trailer0 \n body1 MARK trailer1 \n ...
    pieces = out.split(MARK)
    check(len(pieces) == len(transfers) + 1, f"curl gave {len(pieces) - 1} results for {len(transfers)}")
    results = []
    for i in range(len(transfers)):
        body = pieces[0] if i == 0 else pieces[i].split(b"\n", 1)[1]
        code, version, connects = pieces[i + 1].split(b"\n", 1)[0].decode().split()
        check(version == tr.curl_version, f"curl spoke HTTP/{version}, wanted {tr.curl_version}")
        results.append((int(code), version, int(connects), body))
    return results


def post_args(url: str, path: str, content_type: str = "application/octet-stream") -> list[str]:
    return ["-X", "POST", "-H", f"content-type: {content_type}", "--data-binary", f"@{path}", url]


# --- cases ---------------------------------------------------------------

type CaseFn = Callable[[], Awaitable[dict[str, Any]]]


def cases_for(tr: Tr, p: Payloads, groups: set[str], server: ServerProc) -> list[tuple[str, str, CaseFn]]:
    out: list[tuple[str, str, CaseFn]] = []

    def add(group: str, name: str, fn: CaseFn) -> None:
        if group in groups:
            out.append((group, f"{tr.name}/{name}", fn))

    def ok_version(r: Any) -> None:
        check(r.http_version == tr.version, f"client spoke {r.http_version}, wanted {tr.version}")

    # integrity ------------------------------------------------------------
    for route in ("/body", "/stream"):

        async def stario_sizes(route: str = route) -> dict[str, Any]:
            moved = 0
            async with tr.client() as api:
                for n in SIZES:
                    data = p.raw(n)
                    r = await api.post(route, content=data, headers={"content-type": "application/octet-stream"})
                    ok_version(r)
                    check(r.status_code == 200, f"{n}: status {r.status_code} {r.text[:200]}")
                    check_digest(r.json(), data, f"{route} {n}")
                    moved += n
            return {"bytes": moved}

        async def curl_sizes(route: str = route) -> dict[str, Any]:
            moved = 0
            for n in SIZES:
                [(code, _, _, body)] = await curl_seq(tr, [post_args(tr.base + route, p.raw_file(n))])
                check(code == 200, f"{n}: status {code} {body[:200]!r}")
                check_digest(json.loads(body), p.raw(n), f"{route} {n}")
                moved += n
            return {"bytes": moved}

        add("integrity", f"stario{route}", stario_sizes)
        add("integrity", f"curl{route}", curl_sizes)

    # encodings ------------------------------------------------------------
    async def stario_enc() -> dict[str, Any]:
        moved = 0
        async with tr.client() as api:
            for n in ENC_SIZES:
                body, blob = p.json_body(n)
                r = await api.post("/json", content=body, headers={"content-type": "application/json"})
                ok_version(r)
                check(r.status_code == 200, f"json {n}: {r.status_code} {r.text[:200]}")
                check_digest(r.json(), blob, f"json {n}")
                body2, ctype = p.multipart(n)
                r = await api.post("/form", content=body2, headers={"content-type": ctype})
                check(r.status_code == 200, f"multipart {n}: {r.status_code} {r.text[:200]}")
                check_digest(r.json(), p.raw(n), f"multipart {n}")
                # The client's own multipart encoder, too.
                r = await api.post("/form", data={"name": "stress"}, files={"file": ("b.bin", p.raw(n), "application/octet-stream")})
                check(r.status_code == 200, f"files= {n}: {r.status_code} {r.text[:200]}")
                check_digest(r.json(), p.raw(n), f"files= {n}")
                body3, value = p.form_body(n)
                r = await api.post("/form", content=body3, headers={"content-type": "application/x-www-form-urlencoded"})
                check(r.status_code == 200, f"urlencoded {n}: {r.status_code} {r.text[:200]}")
                check_digest(r.json(), value, f"urlencoded {n}")
                moved += len(body) + len(body2) + n + len(body3)
        return {"bytes": moved}

    async def curl_enc() -> dict[str, Any]:
        moved = 0
        for n in ENC_SIZES:
            body, blob = p.json_body(n)
            jf = p.file(f"json-{n}.json", body)
            body3, value = p.form_body(n)
            ff = p.file(f"form-{n}.txt", body3)
            res = await curl_seq(
                tr,
                [
                    post_args(tr.base + "/json", jf, "application/json"),
                    ["-F", "name=stress", "-F", f"file=@{p.raw_file(n)};type=application/octet-stream", tr.base + "/form"],
                    post_args(tr.base + "/form", ff, "application/x-www-form-urlencoded"),
                ],
            )
            for (code, _, _, rb), what, want in zip(res, ("json", "multipart", "urlencoded"), (blob, p.raw(n), value), strict=True):
                check(code == 200, f"{what} {n}: {code} {rb[:200]!r}")
                check_digest(json.loads(rb), want, f"{what} {n}")
            moved += len(body) + n + len(body3)
        return {"bytes": moved}

    async def stario_form_100m() -> dict[str, Any]:
        n = 100 * MiB
        body, ctype = p.multipart(n)
        async with tr.client() as api:
            r = await api.post("/form", content=body, headers={"content-type": ctype})
            ok_version(r)
            check(r.status_code == 200, f"{r.status_code} {r.text[:200]}")
            check_digest(r.json(), p.raw(n), "multipart 100 MiB")
        return {"bytes": len(body)}

    async def curl_form_100m() -> dict[str, Any]:
        n = 100 * MiB
        [(code, _, _, rb)] = await curl_seq(tr, [["-F", "name=stress", "-F", f"file=@{p.raw_file(n)};type=application/octet-stream", tr.base + "/form"]])
        check(code == 200, f"{code} {rb[:200]!r}")
        check_digest(json.loads(rb), p.raw(n), "multipart 100 MiB")
        return {"bytes": n}

    add("encodings", "stario/json+multipart+urlencoded", stario_enc)
    add("encodings", "curl/json+multipart+urlencoded", curl_enc)
    add("encodings", "stario/read_form-100MiB", stario_form_100m)
    add("encodings", "curl/read_form-100MiB", curl_form_100m)

    # patterns -------------------------------------------------------------
    def expect(route: str, code: int, got: dict[str, Any] | None, data: bytes) -> None:
        if route in ("/sleep-body", "/sleep-stream"):
            check(code == 200, f"{route}: {code}")
            check_digest(got or {}, data, route)
        elif route == "/partial":
            check(code == 200 and (got or {}).get("read", 0) > 0, f"{route}: {code} {got}")
        else:
            check(code == int(route[-3:]), f"{route}: {code}")

    routes = ["/sleep-body", "/sleep-stream", "/partial", "/early413", "/early400"]

    async def stario_patterns() -> dict[str, Any]:
        moved = 0
        async with tr.client() as api:
            for n in PATTERN_SIZES:
                data = p.raw(n)
                for route in routes:
                    r = await api.post(route, content=data, headers={"content-type": "application/octet-stream"})
                    ok_version(r)
                    expect(route, r.status_code, r.json() if r.status_code == 200 else None, data)
                    r2 = await api.get("/small")
                    check(r2.status_code == 200 and r2.text == "ok", f"after {route} {n}: {r2.status_code}")
                    moved += n
        return {"bytes": moved}

    async def curl_patterns() -> dict[str, Any]:
        moved = 0
        reuse: list[int] = []
        for n in PATTERN_SIZES:
            f = p.raw_file(n)
            for route in routes:
                res = await curl_seq(tr, [post_args(tr.base + route, f), [tr.base + "/small"]])
                (code, _, _, rb), (code2, _, connects2, rb2) = res
                expect(route, code, json.loads(rb) if code == 200 else None, p.raw(n))
                check(code2 == 200 and rb2 == b"ok", f"after {route} {n}: {code2} {rb2[:100]!r}")
                reuse.append(connects2)
                moved += n
        return {"bytes": moved, "new_conns_after": sum(reuse)}

    add("patterns", "stario/sleep,partial,early", stario_patterns)
    add("patterns", "curl/sleep,partial,early", curl_patterns)

    # senders --------------------------------------------------------------
    async def slow_gen(data: bytes, piece: int = 64 * KiB, delay: float = 0.05) -> AsyncIterator[bytes]:
        for i in range(0, len(data), piece):
            yield data[i : i + piece]
            await asyncio.sleep(delay)

    async def stario_slow() -> dict[str, Any]:
        n = 3 * MiB
        data = p.raw(n)
        moved = 0
        async with tr.client() as api:
            for route in ("/body", "/stream", "/sleep-body"):
                for length in (False, True):
                    headers = {"content-type": "application/octet-stream"}
                    if length:
                        headers["content-length"] = str(n)
                    r = await api.post(route, content=slow_gen(data), headers=headers)
                    ok_version(r)
                    check(r.status_code == 200, f"{route} length={length}: {r.status_code} {r.text[:200]}")
                    check_digest(r.json(), data, f"slow {route} length={length}")
                    moved += n
        return {"bytes": moved, "slow": True}

    async def curl_slow() -> dict[str, Any]:
        n = 3 * MiB
        f = p.raw_file(n)
        moved = 0
        for route in ("/body", "/stream", "/sleep-body"):
            [(code, _, _, rb)] = await curl_seq(tr, [post_args(tr.base + route, f)], ["--limit-rate", "1280K"])
            check(code == 200, f"{route}: {code} {rb[:200]!r}")
            check_digest(json.loads(rb), p.raw(n), f"slow {route}")
            moved += n
        return {"bytes": moved, "slow": True}

    async def curl_chunked() -> dict[str, Any]:
        moved = 0
        for n in (0, 1, MiB + 1, 10 * MiB):
            for route in ("/body", "/stream"):
                [(code, _, _, rb)] = await curl_seq(tr, [["-H", "transfer-encoding: chunked", *post_args(tr.base + route, p.raw_file(n))]])
                check(code == 200, f"chunked {route} {n}: {code} {rb[:200]!r}")
                check_digest(json.loads(rb), p.raw(n), f"chunked {route} {n}")
                moved += n
        return {"bytes": moved}

    async def stario_abort() -> dict[str, Any]:
        data = p.raw(10 * MiB)

        form, ctype = p.multipart(10 * MiB)

        async def dies(body: bytes) -> AsyncIterator[bytes]:
            yield body[: 3 * MiB // 2]
            await asyncio.sleep(0.3)
            raise ConnectionAbortedError("client gives up")

        seen = []
        async with tr.client() as api:
            for route in ("/body", "/stream", "/sleep-body", "/form"):
                body = form if route == "/form" else data
                headers = {"content-type": ctype if route == "/form" else "application/octet-stream"}
                try:
                    await api.post(route, content=dies(body), headers={**headers, "content-length": str(len(body))})
                    seen.append("answered")
                except Exception as exc:
                    seen.append(type(exc).__name__)
                # Cancel mid-upload as well.
                task = asyncio.ensure_future(api.post(route, content=slow_gen(body), headers=headers))
                await asyncio.sleep(0.4)
                task.cancel()
                try:
                    await task
                except BaseException:
                    pass
                r = await api.get("/small")
                check(r.status_code == 200, f"after abort {route}: {r.status_code}")
        async with tr.client() as api:
            r = await api.post("/body", content=data)
            check_digest(r.json(), data, "after aborts")
        return {"bytes": len(data), "client_saw": ",".join(sorted(set(seen)))}

    async def curl_abort() -> dict[str, Any]:
        f = p.raw_file(10 * MiB)
        for route in ("/body", "/stream", "/sleep-body"):
            rc, _, _ = await curl([*tr.curl, "--limit-rate", "2M", "--max-time", "1", *post_args(tr.base + route, f)])
            check(rc == 28, f"curl abort {route}: rc={rc}, expected a timeout (28)")
        [(code, _, _, rb)] = await curl_seq(tr, [post_args(tr.base + "/body", f)])
        check(code == 200, f"after aborts: {code}")
        check_digest(json.loads(rb), p.raw(10 * MiB), "after aborts")
        return {"bytes": 10 * MiB}

    async def stario_over_limit() -> dict[str, Any]:
        detail = []
        async with tr.client() as api:
            for n in (SMALL_LIMIT + 1, 3 * MiB, 100 * MiB):
                data = p.raw(n)
                for route in ("/limited", "/limited-stream"):
                    for length in (True, False):
                        content = data if length else slow_gen(data, 256 * KiB, 0)
                        try:
                            r = await api.post(route, content=content, headers={"content-type": "application/octet-stream"})
                            check(r.status_code == 413, f"{route} {n} length={length}: {r.status_code}")
                            detail.append("413")
                        except Fail:
                            raise
                        except Exception as exc:
                            # The server may close (HTTP/1.1) before the client
                            # finished sending; then the client sees an error.
                            detail.append(type(exc).__name__)
                        r = await api.get("/small")
                        check(r.status_code == 200, f"after 413 {route} {n}: {r.status_code}")
            r = await api.post("/limited", content=p.raw(SMALL_LIMIT))
            check(r.status_code == 200, f"at the limit: {r.status_code}")
        return {"bytes": 0, "client_saw": ",".join(f"{d}x{detail.count(d)}" for d in sorted(set(detail)))}

    async def curl_over_limit() -> dict[str, Any]:
        conns = []
        for n in (SMALL_LIMIT + 1, 3 * MiB, 100 * MiB):
            f = p.raw_file(n)
            for route in ("/limited", "/limited-stream"):
                for chunked in (False, True):
                    extra = ["-H", "transfer-encoding: chunked"] if chunked and not tr.h2 else []
                    res = await curl_seq(tr, [[*extra, *post_args(tr.base + route, f)], [tr.base + "/small"]])
                    (code, _, _, _), (code2, _, c2, _) = res
                    check(code == 413, f"{route} {n} chunked={chunked}: {code}")
                    check(code2 == 200, f"after 413: {code2}")
                    conns.append(c2)
        return {"bytes": 0, "new_conns_after": sum(conns), "of": len(conns)}

    add("senders", "stario/slow", stario_slow)
    add("senders", "curl/slow", curl_slow)
    if not tr.h2:
        add("senders", "curl/chunked", curl_chunked)
    add("senders", "stario/abort", stario_abort)
    add("senders", "curl/abort", curl_abort)
    add("senders", "stario/over-limit", stario_over_limit)
    add("senders", "curl/over-limit", curl_over_limit)

    # concurrency ----------------------------------------------------------
    up = 5 * MiB

    async def small_probe_curl(count: int) -> list[float]:
        args: list[str] = []
        for i in range(count):
            if i:
                args.append("--next")
            args += [*tr.curl, "-o", "/dev/null", "-w", "%{time_total}\n", tr.base + "/small"]
        rc, out, err = await curl(args)
        check(rc == 0, f"probe rc={rc} {err[-200:]!r}")
        return [float(x) for x in out.split()][1:]  # the first one connects

    async def probe_while(work: Awaitable[Any]) -> tuple[Any, list[float]]:
        """Small requests from another process (curl) while `work` runs."""
        task = asyncio.ensure_future(work)
        lat: list[float] = []
        while not task.done():
            lat += await small_probe_curl(20)
        return await task, lat

    def p99(xs: list[float]) -> float:
        xs = sorted(xs)
        return xs[min(len(xs) - 1, int(0.99 * len(xs)))] * 1000 if xs else float("nan")

    async def stario_concurrent(one_conn: bool) -> dict[str, Any]:
        data = p.raw(up)
        idle = await small_probe_curl(100)
        lat_same: list[float] = []
        done = asyncio.Event()

        async def probe_same(api: Any) -> None:
            while not done.is_set():
                t = time.perf_counter()
                r = await api.get("/small")
                lat_same.append(time.perf_counter() - t)
                check(r.status_code == 200, "small")
                await asyncio.sleep(0.005)

        async def one(api: Any, i: int) -> None:
            route = "/body" if i % 2 else "/stream"
            r = await api.post(route, content=data, headers={"content-type": "application/octet-stream"})
            check(r.status_code == 200, f"upload {i}: {r.status_code}")
            check_digest(r.json(), data, f"upload {i}")

        if one_conn:
            async with tr.client() as api:
                await api.get("/small")  # one connection, then 50 streams on it
                probe = asyncio.ensure_future(probe_same(api))
                _, busy_lat = await probe_while(asyncio.gather(*(one(api, i) for i in range(50))))
                done.set()
                await probe
        else:
            clients = [tr.client() for _ in range(50)] if tr.h2 else None
            async with tr.client() as shared:
                apis = clients if clients else [shared] * 50
                _, busy_lat = await probe_while(asyncio.gather(*(one(api, i) for i, api in enumerate(apis))))
                if clients:
                    for c in clients:
                        await c.aclose()
        return {
            "bytes": 50 * up,
            "p99_idle_ms": round(p99(idle), 2),
            "p99_busy_ms": round(p99(busy_lat), 2),
            **({"p99_same_conn_ms": round(p99(lat_same), 2)} if one_conn else {}),
        }

    async def curl_concurrent() -> dict[str, Any]:
        f = p.raw_file(up)
        # --next per transfer: a repeated --data-binary joins into one body.
        args = ["-Z", "--parallel-max", "50"]
        for i in range(50):
            args += [*(["--next"] if i else []), *tr.curl, "-w", "##%{http_code} %{num_connects}\n", *post_args(tr.base + "/body", f)]
        (rc, out, err), busy_lat = await probe_while(curl(args))
        check(rc == 0, f"curl -Z rc={rc} {err[-200:]!r}")
        want = sha(p.raw(up))
        check(out.count(want.encode()) == 50, f"curl -Z: {out.count(want.encode())}/50 digests match")
        lines = [line.split() for line in out.decode().split("##")[1:]]
        codes = [line[0] for line in lines]
        check(codes.count("200") == 50, f"codes {codes}")
        return {"bytes": 50 * up, "p99_busy_ms": round(p99(busy_lat), 2), "connects": sum(int(line[1]) for line in lines)}

    if tr.h2:
        add("concurrency", "stario/50x5MiB-one-conn", lambda: stario_concurrent(True))
    add("concurrency", "stario/50x5MiB-50-conns", lambda: stario_concurrent(False))
    add("concurrency", "curl/50x5MiB-parallel", curl_concurrent)

    # responses ------------------------------------------------------------
    big = 100 * MiB

    async def stario_download() -> dict[str, Any]:
        async with tr.client() as api:
            async with api.stream("GET", f"/download?n={big}") as r:
                ok_version(r)
                h = hashlib.sha256()
                n = 0
                async for piece in r.iter_bytes():
                    h.update(piece)
                    n += len(piece)
            check(n == big and h.hexdigest() == download_sha(big), f"download: {n} bytes, sha mismatch={h.hexdigest() != download_sha(big)}")
        return {"bytes": big}

    async def curl_download() -> dict[str, Any]:
        [(code, _, _, body)] = await curl_seq(tr, [[f"{tr.base}/download?n={big}"]])
        check(code == 200 and len(body) == big and sha(body) == download_sha(big), f"curl download {code} {len(body)}")
        return {"bytes": big}

    async def curl_slow_reader() -> dict[str, Any]:
        n = 16 * MiB
        rss0 = server.ps.memory_info().rss
        [(code, _, _, body)] = await curl_seq(tr, [[f"{tr.base}/download?n={n}"]], ["--limit-rate", "4M"])
        check(code == 200 and sha(body) == download_sha(n), f"slow reader {code} {len(body)}")
        return {"bytes": n, "rss_start": rss0, "slow": True}

    async def stario_slow_reader() -> dict[str, Any]:
        # Read 64 KiB every 50 ms for 3 s, then the rest at full speed.
        async with tr.client() as api:
            async with api.stream("GET", f"/download?n={big}") as r:
                h = hashlib.sha256()
                n = 0
                t_end = time.monotonic() + 3
                since = 0
                async for piece in r.iter_bytes():
                    h.update(piece)
                    n += len(piece)
                    since += len(piece)
                    if time.monotonic() < t_end and since >= 64 * KiB:
                        since = 0
                        await asyncio.sleep(0.05)
            check(n == big and h.hexdigest() == download_sha(big), "slow reader digest")
        return {"bytes": big}

    async def stario_sse() -> dict[str, Any]:
        async with tr.client() as api:
            async with api.stream("GET", f"/sse?n={SSE_EVENTS}") as r:
                ok_version(r)
                buf = bytearray()
                async for piece in r.iter_bytes():
                    buf += piece
        want = b"".join(b"data: %d\n\n" % i for i in range(SSE_EVENTS))
        check(bytes(buf) == want, f"sse: {len(buf)} bytes, want {len(want)}")
        return {"bytes": len(buf), "events": SSE_EVENTS}

    async def curl_sse() -> dict[str, Any]:
        [(code, _, _, body)] = await curl_seq(tr, [["-N", f"{tr.base}/sse?n={SSE_EVENTS}"]])
        want = b"".join(b"data: %d\n\n" % i for i in range(SSE_EVENTS))
        check(code == 200 and body == want, f"curl sse {code} {len(body)}")
        return {"bytes": len(body), "events": SSE_EVENTS}

    async def wait_disconnects(before: int, want: int) -> int:
        deadline = time.monotonic() + 5
        while True:
            got = server.stats()["disconnects"] - before
            if got >= want or time.monotonic() > deadline:
                return got
            await asyncio.sleep(0.05)

    async def stario_leave() -> dict[str, Any]:
        before = server.stats()["disconnects"]
        moved = 0
        # Slow SSE reader for 2 s, then it leaves; a download left at 10 MiB.
        async with tr.client() as api:
            async with api.stream("GET", "/sse-forever") as r:
                t_end = time.monotonic() + 2
                async for piece in r.iter_bytes():
                    moved += len(piece)
                    await asyncio.sleep(0.01)
                    if time.monotonic() > t_end:
                        break
        async with tr.client() as api:
            async with api.stream("GET", f"/download?n={big}") as r:
                async for piece in r.iter_bytes():
                    moved += len(piece)
                    if moved > 10 * MiB:
                        break
        seen = await wait_disconnects(before, 2)
        check(seen >= 2, f"handlers saw {seen}/2 disconnects")
        return {"bytes": moved, "disconnects_seen": seen}

    async def curl_leave() -> dict[str, Any]:
        before = server.stats()["disconnects"]
        rc, _, _ = await curl([*tr.curl, "-N", "--limit-rate", "200K", "--max-time", "2", "-o", "/dev/null", tr.base + "/sse-forever"])
        check(rc == 28, f"curl sse leave rc={rc}")
        rc, _, _ = await curl([*tr.curl, "--max-filesize", str(10 * MiB), "--max-time", "1", "--limit-rate", "8M", "-o", "/dev/null", f"{tr.base}/download?n={big}"])
        check(rc in (28, 56, 63), f"curl download leave rc={rc}")
        seen = await wait_disconnects(before, 2)
        check(seen >= 2, f"handlers saw {seen}/2 disconnects")
        return {"bytes": 0, "disconnects_seen": seen}

    async def stario_llm() -> dict[str, Any]:
        n = 10 * MiB
        data = p.raw(n)
        async with tr.client() as api:
            for route in ("/llm", "/llm-duplex"):
                async with api.stream("POST", route, content=data, headers={"content-type": "application/octet-stream"}) as r:
                    ok_version(r)
                    buf = bytearray()
                    async for piece in r.iter_bytes():
                        buf += piece
                text = bytes(buf)
                check(text.endswith(b"data: done %d %s\n\n" % (n, sha(data).encode())), f"{route}: bad tail {text[-120:]!r}")
                check(text.count(b"data: token ") >= LLM_TOKENS, f"{route}: {text.count(b'data: token ')} tokens")
        return {"bytes": 2 * n, "tokens": 2 * LLM_TOKENS}

    async def curl_llm() -> dict[str, Any]:
        n = 10 * MiB
        f = p.raw_file(n)
        for route in ("/llm", "/llm-duplex"):
            [(code, _, _, body)] = await curl_seq(tr, [["-N", *post_args(tr.base + route, f)]])
            check(code == 200 and body.endswith(b"data: done %d %s\n\n" % (n, sha(p.raw(n)).encode())), f"curl {route} {code} {body[-120:]!r}")
            check(body.count(b"data: token ") >= LLM_TOKENS, f"curl {route}: tokens")
        return {"bytes": 2 * n}

    async def stario_multi_download() -> dict[str, Any]:
        n = 10 * MiB
        want = download_sha(n)
        async with tr.client() as api:
            await api.get("/small")

            async def one() -> None:
                async with api.stream("GET", f"/download?n={n}") as r:
                    h = hashlib.sha256()
                    async for piece in r.iter_bytes():
                        h.update(piece)
                check(h.hexdigest() == want, "multi download digest")

            await asyncio.gather(*(one() for _ in range(10)))
        return {"bytes": 10 * n}

    async def curl_multi_download() -> dict[str, Any]:
        n = 10 * MiB
        args = ["-Z", "--parallel-max", "10"]
        for i in range(10):
            args += [*(["--next"] if i else []), *tr.curl, "-w", "##%{http_code} %{num_connects} %{size_download}\n", "-o", "/dev/null", f"{tr.base}/download?n={n}"]
        rc, out, err = await curl(args)
        check(rc == 0, f"curl -Z rc={rc} {err[-200:]!r}")
        lines = [line.split() for line in out.decode().split("##")[1:]]
        check([(c, int(z)) for c, _, z in lines] == [("200", n)] * 10, f"codes, sizes {lines}")
        return {"bytes": 10 * n, "connects": sum(int(k) for _, k, _ in lines)}

    add("responses", "stario/download-100MiB", stario_download)
    add("responses", "curl/download-100MiB", curl_download)
    add("responses", "stario/slow-reader-100MiB", stario_slow_reader)
    add("responses", "curl/slow-reader-16MiB", curl_slow_reader)
    add("responses", "stario/sse-100k", stario_sse)
    add("responses", "curl/sse-100k", curl_sse)
    add("responses", "stario/leave-mid-stream", stario_leave)
    add("responses", "curl/leave-mid-stream", curl_leave)

    def read_then_reset(path: str, nbytes: int) -> None:
        # A client that reads fast, then resets: no TLS close_notify, and
        # unread data makes the kernel send RST (a killed browser tab).
        raw = socket.create_connection(("127.0.0.1", tr.port))
        sock = raw
        if tr.tls:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            sock = ctx.wrap_socket(raw, server_hostname="localhost")
        sock.settimeout(10)
        sock.sendall(f"GET {path} HTTP/1.1\r\nhost: localhost\r\n\r\n".encode())
        got = 0
        while got < nbytes:
            piece = sock.recv(65536)
            if not piece:
                break
            got += len(piece)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        sock.close()

    async def raw_reset() -> dict[str, Any]:
        # Regression: on uvloop over TLS, a reset left `write(); await
        # drain()` loops spinning with the event loop held (5.11.1).
        before = server.stats()["disconnects"]
        for path in ("/sse-forever", f"/download?n={10 * 1024 * MiB}"):
            for _ in range(5):
                await asyncio.to_thread(read_then_reset, path, 2 * MiB)
                t = time.monotonic()
                try:
                    await asyncio.to_thread(server.stats)
                except OSError as exc:
                    raise Fail(f"server stopped answering after a reset on {path}: {exc}") from None
                check(time.monotonic() - t < 1, f"a request after a reset on {path} took {time.monotonic() - t:.2f}s")
        seen = await wait_disconnects(before, 10)
        check(seen >= 10, f"handlers saw {seen}/10 disconnects")
        return {"bytes": 20 * MiB, "disconnects_seen": seen}

    if not tr.h2:
        add("responses", "raw/reset-mid-stream", raw_reset)
    add("responses", "stario/llm-10MiB", stario_llm)
    add("responses", "curl/llm-10MiB", curl_llm)
    if tr.h2:
        add("responses", "stario/10x10MiB-one-conn", stario_multi_download)
        add("responses", "curl/10x10MiB-parallel", curl_multi_download)
    return out


async def settle(server: ServerProc, base: dict[str, Any]) -> dict[str, Any]:
    deadline = time.monotonic() + 8
    while True:
        s = server.stats()
        if (s["in_flight"] <= 1 and s["tasks"] <= base["tasks"] and s["fds"] <= base["fds"]) or time.monotonic() > deadline:
            return s
        await asyncio.sleep(0.1)


async def run_server(server: ServerProc, transports: list[str], groups: set[str], p: Payloads, cert: str, only: str | None) -> list[dict[str, Any]]:
    # Warm: imports, one connection per listener.
    for name in transports:
        tr = Tr(name, server, cert)
        async with tr.client() as api:
            await api.post("/body", content=b"x" * 100)
    await asyncio.sleep(0.5)
    base = server.stats()
    results = []
    for name in transports:
        tr = Tr(name, server, cert)
        for group, case, fn in cases_for(tr, p, groups, server):
            if only and only not in case:
                continue
            before = server.stats()
            cpu0 = server.cpu()
            rss0 = server.ps.memory_info().rss
            t0 = time.perf_counter()
            err = None
            extra: dict[str, Any] = {}
            with Sampler(server) as sampler:
                try:
                    extra = await asyncio.wait_for(fn(), CASE_TIMEOUT)
                except Fail as exc:
                    err = str(exc)
                except BaseException as exc:  # noqa: BLE001 - report every failure
                    err = f"{type(exc).__name__}: {exc}"
            wall = time.perf_counter() - t0
            cpu = server.cpu() - cpu0
            try:
                after = await settle(server, base)
            except OSError:
                print(f"FAIL {server.label:<10} {case:<42} the server stopped answering", flush=True)
                results.append({"server": server.label, "group": group, "case": case, "ok": False, "error": "server stopped answering", "wall": round(wall, 3), "mb_s": None, "rss_start_mb": 0, "rss_peak_mb": round(sampler.peak / MiB, 1), "rss_growth_mb": 0, "cpu": round(cpu, 3), "conns_peak": 0, "leaked_tasks": 0, "leaked_fds": 0, "in_flight": 0, "exc": {}})
                return results
            moved = extra.pop("bytes", 0)
            row = {
                "server": server.label,
                "group": group,
                "case": case,
                "ok": err is None,
                "error": err,
                "wall": round(wall, 3),
                "mb_s": round(moved / wall / 1e6, 1) if moved else None,
                "rss_start_mb": round(rss0 / MiB, 1),
                "rss_peak_mb": round(sampler.peak / MiB, 1),
                "rss_growth_mb": round(max(0, sampler.peak - rss0) / MiB, 1),
                "cpu": round(cpu, 3),
                "conns_peak": sampler.conns,
                "leaked_tasks": after["tasks"] - base["tasks"],
                "leaked_fds": after["fds"] - base["fds"],
                "in_flight": after["in_flight"] - 1,
                "exc": {k: after.get(k, 0) - before.get(k, 0) for k in after if k.startswith("exc_") and after.get(k, 0) != before.get(k, 0)},
                **extra,
            }
            results.append(row)
            flag = "ok  " if row["ok"] else "FAIL"
            print(
                f"{flag} {server.label:<10} {case:<42} {wall:7.2f}s {row['mb_s'] or 0:7.1f}MB/s "
                f"rss {row['rss_peak_mb']:6.1f}MB +{row['rss_growth_mb']:5.1f} cpu {cpu:6.2f}s tasks {row['leaked_tasks']:+d} fds {row['leaked_fds']:+d}"
                + (f"  {err}" if err else "")
                + (f"  {extra}" if extra else ""),
                flush=True,
            )
    return results


def report(rows: list[dict[str, Any]]) -> None:
    servers = list(dict.fromkeys(r["server"] for r in rows))
    groups = list(dict.fromkeys(r["group"] for r in rows))
    print("| group | " + " | ".join(servers) + " |")
    print("|---|" + "---|" * len(servers))
    for g in groups:
        cells = []
        for s in servers:
            rs = [r for r in rows if r["server"] == s and r["group"] == g]
            if not rs:
                cells.append("-")
                continue
            ok = sum(r["ok"] for r in rs)
            wall = sum(r["wall"] for r in rs)
            cpu = sum(r["cpu"] for r in rs)
            peak = max(r["rss_peak_mb"] for r in rs)
            growth = max(r["rss_growth_mb"] for r in rs)
            leaks = max(max(r["leaked_tasks"], r["leaked_fds"], r["in_flight"]) for r in rs)
            cells.append(f"{ok}/{len(rs)} pass, {wall:.1f}s wall, {cpu:.1f}s cpu, peak {peak:.0f} MB (+{growth:.0f}), leaks {leaks}")
        print(f"| {g} | " + " | ".join(cells) + " |")
    print()
    cases = list(dict.fromkeys(r["case"] for r in rows))
    print("| case | " + " | ".join(f"{s} wall / cpu / MB/s" for s in servers) + " |")
    print("|---|" + "---|" * len(servers))
    for c in cases:
        cells = []
        for s in servers:
            r = next((r for r in rows if r["server"] == s and r["case"] == c), None)
            if r is None:
                cells.append("-")
            else:
                mark = "" if r["ok"] else "FAIL "
                cells.append(f"{mark}{r['wall']:.2f}s / {r['cpu']:.2f}s / {r['mb_s'] or '-'}")
        print(f"| {c} | " + " | ".join(cells) + " |")


async def driver(args: argparse.Namespace) -> None:
    work = Path(args.work or tempfile.mkdtemp(prefix="body-stress-"))
    work.mkdir(parents=True, exist_ok=True)
    cert, key = make_certs(work)
    p = Payloads(work)
    groups = set(args.only.split(",")) if args.only else {"integrity", "encodings", "patterns", "senders", "concurrency", "responses"}
    transports = args.transports.split(",")
    rows: list[dict[str, Any]] = []
    for spec in args.server:
        label, _, python = spec.partition("=")
        if os.sep in python:
            python = os.path.abspath(python)  # the server runs in the work folder
        server = ServerProc(label, python, work, cert, key, args.loop)
        print(f"# {label}: {server.info}", flush=True)
        try:
            rows += await run_server(server, transports, groups, p, cert, args.case)
        finally:
            server.stop()
        if args.out:
            Path(args.out).write_text(json.dumps(rows, indent=1))
    print()
    report(rows)
    failed = [r for r in rows if not r["ok"]]
    if failed:
        sys.exit(1)


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "--serve":
        port, tls_port, cert, key, loop = sys.argv[2:7]
        server_main(int(port), int(tls_port), cert, key, loop)
        return
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--server", action="append", default=[], help="label=python (repeat)")
    ap.add_argument("--only", help="comma list of groups")
    ap.add_argument("--case", help="run cases whose name contains this")
    ap.add_argument("--transports", default="h1,h1tls,h2tls,h2c")
    ap.add_argument("--loop", choices=["auto", "ringloop", "uvloop", "asyncio"], default="asyncio", help="the server's event loop")
    ap.add_argument("--work", help="folder for payload files and certificates")
    ap.add_argument("--out", help="write results as JSON")
    ap.add_argument("--report", nargs="+", help="print tables from JSON results")
    args = ap.parse_args()
    if args.report:
        rows = []
        for f in args.report:
            rows += json.loads(Path(f).read_text())
        report(rows)
        return
    if not args.server:
        args.server = [f"this={sys.executable}"]
    asyncio.run(driver(args))


if __name__ == "__main__":
    main()
