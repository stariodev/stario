"""Real peers on loopback for the network transport's tests.

- `serve_app`: a Stario app on the production protocol, with or without TLS,
  counting the connections it accepted.
- `serve_raw`: an asyncio server running a handler, for hostile peers.
- `Certs`: a throwaway CA and the certificates the TLS tests need, made with
  the `openssl` command (tests skip without it).
- `ConnectProxy`: a small HTTP proxy (CONNECT, and absolute-form requests)
  that records what reached it.
- `no_leaks`: no socket, task or tick entry left after a test.
"""

from __future__ import annotations

import asyncio
import gc
import os
import shutil
import socket
import ssl
import subprocess
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from stario.http.compression import CompressionConfig
from stario.telemetry.noop import NoOpTracer
from stario_cython.protocol import Connections, HttpProtocol, loop_connections

# How early a loop timer may fire on a real clock: libuv counts whole
# milliseconds, and a loop time is a float, so a deadline of 0.5 s can read
# 0.4999 s. The client treats its timer's moment as the deadline.
TIMER_SLACK = 2e-3

DATE = b"date: Tue, 18 Aug 2026 00:00:00 GMT\r\n"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@dataclass
class Served:
    port: int
    accepted: int = 0
    open: int = 0
    peak: int = 0
    protocols: list[Any] = field(default_factory=list)

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"


@asynccontextmanager
async def serve_app(
    app: Any,
    *,
    tls: ssl.SSLContext | None = None,
    compression: CompressionConfig | None = None,
    keep_alive_timeout: float = 60.0,
) -> AsyncIterator[Served]:
    loop = asyncio.get_running_loop()
    connections = Connections(date=DATE)
    served = Served(port=0)

    class Counting(HttpProtocol):
        def connection_made(self, transport: Any) -> None:
            served.accepted += 1
            served.open += 1
            served.peak = max(served.peak, served.open)
            served.protocols.append(self)
            super().connection_made(transport)

        def connection_lost(self, exc: Exception | None) -> None:
            served.open -= 1
            super().connection_lost(exc)

    def factory() -> HttpProtocol:
        return Counting(
            loop,
            app,
            NoOpTracer(),
            compression if compression is not None else CompressionConfig(),
            connections,
            keep_alive_timeout=keep_alive_timeout,
            header_timeout=60.0,
            body_timeout=60.0,
            write_timeout=60.0,
        )

    server = await loop.create_server(factory, "127.0.0.1", 0, ssl=tls)
    served.port = server.sockets[0].getsockname()[1]
    try:
        yield served
    finally:
        server.close()
        for protocol in list(connections):
            if protocol.transport is not None:
                protocol.transport.abort()
        await server.wait_closed()


type Handler = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]


@dataclass
class Raw:
    port: int
    connections: int = 0
    requests: list[bytes] = field(default_factory=list)

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"


@asynccontextmanager
async def serve_raw(
    handler: Callable[
        [Raw, asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]
    ],
) -> AsyncIterator[Raw]:
    """Run `handler(raw, reader, writer)` per connection; every writer closed at the end."""
    raw = Raw(port=0)
    writers: set[asyncio.StreamWriter] = set()
    tasks: set[asyncio.Task[Any]] = set()

    async def run(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        raw.connections += 1
        writers.add(writer)
        task = asyncio.current_task()
        assert task is not None
        tasks.add(task)
        try:
            await handler(raw, reader, writer)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            tasks.discard(task)
            writer.transport.abort()
            writers.discard(writer)

    server = await asyncio.start_server(run, "127.0.0.1", 0)
    raw.port = server.sockets[0].getsockname()[1]
    try:
        yield raw
    finally:
        server.close()
        for task in list(tasks):
            task.cancel()
        for writer in list(writers):
            writer.transport.abort()
        if tasks:
            await asyncio.wait(list(tasks), timeout=5)
        await server.wait_closed()


async def read_request(reader: asyncio.StreamReader) -> bytes:
    """One request head (and a Content-Length body), as bytes."""
    head = await reader.readuntil(b"\r\n\r\n")
    for line in head.split(b"\r\n"):
        if line.lower().startswith(b"content-length:"):
            n = int(line.split(b":", 1)[1])
            return head + await reader.readexactly(n)
    if b"transfer-encoding: chunked" in head.lower():
        body = b""
        while True:
            size_line = await reader.readuntil(b"\r\n")
            size = int(size_line.strip(), 16)
            body += await reader.readexactly(size + 2)
            if size == 0:
                return head + body
    return head


def ok(body: bytes = b"ok", *, extra: bytes = b"") -> bytes:
    return (
        b"HTTP/1.1 200 OK\r\ncontent-length: %d\r\n" % len(body)
        + extra
        + b"\r\n"
        + body
    )


# -- certificates -------------------------------------------------------------


class Certs:
    """A throwaway CA, and leaves signed by it (or not)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.ca = path / "ca.pem"

    def server_context(
        self,
        name: str = "leaf",
        *,
        alpn: list[str] | None = None,
        maximum: ssl.TLSVersion | None = None,
    ) -> ssl.SSLContext:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        if maximum is not None:
            ctx.minimum_version = ssl.TLSVersion.MINIMUM_SUPPORTED
            ctx.maximum_version = maximum
        ctx.load_cert_chain(self.path / f"{name}.pem", self.path / f"{name}.key")
        ctx.set_alpn_protocols(alpn if alpn is not None else ["h2", "http/1.1"])
        return ctx

    def client_context(self) -> ssl.SSLContext:
        from stario.http.client import tls_context

        return tls_context(cafile=self.ca)


def _openssl(*args: str) -> None:
    subprocess.run(["openssl", *args], check=True, capture_output=True, text=True)


def make_certs(path: Path) -> Certs:
    if shutil.which("openssl") is None:
        pytest.skip("openssl is not installed")
    # A named curve: LibreSSL writes explicit parameters unless told, and
    # OpenSSL 3 refuses a certificate whose key has them.
    key = [
        "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
        "-pkeyopt", "ec_param_enc:named_curve", "-nodes",
    ]  # fmt: skip

    def self_signed(name: str, cn: str, extensions: str) -> None:
        # A config of its own: OpenSSL 1.1's default one adds CA extensions
        # to `req -x509`, and `-addext` then repeats them (an invalid
        # certificate). Paths in an OpenSSL config use forward slashes: a
        # backslash is an escape there (Windows).
        cfg = path / f"{name}.cnf"
        cfg.write_text(
            "[req]\nprompt = no\ndistinguished_name = dn\nx509_extensions = ext\n"
            f"[dn]\nCN = {cn}\n[ext]\n{extensions}"
        )
        _openssl(
            "req", "-x509", "-sha256", *key, "-config", cfg.as_posix(),
            "-keyout", str(path / f"{name}.key"), "-out", str(path / f"{name}.pem"),
            "-days", "2",
        )  # fmt: skip

    self_signed(
        "ca",
        "Stario Test CA",
        "basicConstraints = critical,CA:TRUE\n"
        "keyUsage = critical,keyCertSign,cRLSign\n"
        "subjectKeyIdentifier = hash\n",
    )

    def leaf(name: str, san: str, dates: tuple[str, str] | None = None) -> None:
        ext = path / f"{name}.ext"
        ext.write_text(
            f"subjectAltName={san}\nbasicConstraints=critical,CA:FALSE\n"
            "keyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\n"
            "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid,issuer\n"
        )
        _openssl(
            "req", *key, "-keyout", str(path / f"{name}.key"),
            "-out", str(path / f"{name}.csr"), "-subj", f"/CN={name}",
        )  # fmt: skip
        if dates is None:
            _openssl(
                "x509", "-req", "-sha256", "-in", str(path / f"{name}.csr"),
                "-CA", str(path / "ca.pem"), "-CAkey", str(path / "ca.key"),
                "-CAcreateserial", "-out", str(path / f"{name}.pem"),
                "-extfile", str(ext), "-days", "2",
            )  # fmt: skip
            return
        # Fixed dates: `openssl ca -startdate/-enddate` works on OpenSSL 1.1,
        # 3.x, 4.x and LibreSSL; `x509 -not_before` needs OpenSSL 3.4+, which
        # the manylinux and macOS wheel test images do not have.
        db = path / f"{name}-ca"
        db.mkdir()
        (db / "index.txt").write_text("")
        (db / "serial").write_text("1000\n")
        cfg = db / "ca.cnf"
        cfg.write_text(
            f"[ca]\ndefault_ca = test\n[test]\n"
            f"database = {(db / 'index.txt').as_posix()}\n"
            f"new_certs_dir = {db.as_posix()}\nserial = {(db / 'serial').as_posix()}\n"
            "default_md = sha256\npolicy = any\nunique_subject = no\n"
            "[any]\ncommonName = supplied\n"
        )
        _openssl(
            "ca", "-batch", "-notext", "-config", str(cfg),
            "-cert", str(path / "ca.pem"), "-keyfile", str(path / "ca.key"),
            "-in", str(path / f"{name}.csr"), "-out", str(path / f"{name}.pem"),
            "-extfile", str(ext), "-startdate", dates[0], "-enddate", dates[1],
        )  # fmt: skip

    leaf("leaf", "DNS:localhost,IP:127.0.0.1")
    leaf("other", "DNS:other.test")
    leaf(
        "expired", "DNS:localhost,IP:127.0.0.1", ("20200101000000Z", "20200102000000Z")
    )
    self_signed("self", "localhost", "subjectAltName = DNS:localhost,IP:127.0.0.1\n")
    return Certs(path)


@pytest.fixture(scope="session")
def certs() -> Any:
    with tempfile.TemporaryDirectory() as tmp:
        yield make_certs(Path(tmp))


# -- a CONNECT proxy ----------------------------------------------------------


@dataclass
class ProxyLog:
    port: int
    heads: list[bytes] = field(default_factory=list)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


@asynccontextmanager
async def connect_proxy(
    target_port: int,
    *,
    answer: bytes | None = None,
    byte_by_byte: bool = False,
) -> AsyncIterator[ProxyLog]:
    """An HTTP proxy that sends every target to 127.0.0.1:`target_port`.

    CONNECT opens a tunnel and relays bytes as they are. An absolute-form
    request is rewritten to origin form (without `Proxy-Authorization`, as
    a real proxy does) and relayed. `answer` replaces the CONNECT answer
    (and ends the connection), for refusing proxies.
    """
    log = ProxyLog(port=0)

    async def relay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()
        except ConnectionError:
            pass
        finally:
            writer.transport.abort()

    async def handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
        except (asyncio.IncompleteReadError, ConnectionError):
            writer.transport.abort()
            return
        log.heads.append(head)
        if head.startswith(b"CONNECT "):
            reply = (
                answer
                if answer is not None
                else b"HTTP/1.1 200 Connection established\r\n\r\n"
            )
            if byte_by_byte:
                for i in range(len(reply)):
                    writer.write(reply[i : i + 1])
                    await writer.drain()
                    await asyncio.sleep(0)
            else:
                writer.write(reply)
            if answer is not None:
                await writer.drain()
                writer.transport.abort()
                return
            up_reader, up_writer = await asyncio.open_connection(
                "127.0.0.1", target_port
            )
        else:
            line, _, rest = head.partition(b"\r\n")
            method, target, version = line.split(b" ")
            path = b"/" + target.split(b"/", 3)[3] if target.count(b"/") >= 3 else b"/"
            kept = [
                h
                for h in rest.split(b"\r\n")
                if not h.lower().startswith(b"proxy-authorization:")
            ]
            up_reader, up_writer = await asyncio.open_connection(
                "127.0.0.1", target_port
            )
            up_writer.write(
                b" ".join((method, path, version)) + b"\r\n" + b"\r\n".join(kept)
            )
        await asyncio.gather(relay(reader, up_writer), relay(up_reader, writer))

    tasks: set[asyncio.Task[Any]] = set()

    async def run(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        tasks.add(task)
        try:
            await handle(reader, writer)
        finally:
            tasks.discard(task)
            writer.transport.abort()

    server = await asyncio.start_server(run, "127.0.0.1", 0)
    log.port = server.sockets[0].getsockname()[1]
    try:
        yield log
    finally:
        server.close()
        for task in list(tasks):
            task.cancel()
        if tasks:
            await asyncio.wait(list(tasks), timeout=5)
        await server.wait_closed()


# -- leaks ----------------------------------------------------------------------


def open_fds() -> set[int]:
    return {int(n) for n in os.listdir("/dev/fd")}


async def settle(rounds: int = 10) -> None:
    """Let closes finish: connection_lost callbacks, TLS shutdowns, peers' FINs."""
    for _ in range(rounds):
        await asyncio.sleep(0.05)


@pytest.fixture
async def no_leaks() -> AsyncIterator[None]:
    """After the test: no new open file descriptor, no task, no tick entry."""
    if not os.path.isdir("/dev/fd"):
        pytest.skip("needs /dev/fd to count open sockets")
    loop = asyncio.get_running_loop()
    # The system resolver keeps its own sockets open after its first use
    # (on macOS, to mDNSResponder): open them before counting.
    socket.getaddrinfo("localhost", 80)
    # libuv (uvloop) keeps one spare descriptor (/dev/null) from its first
    # listening socket on: open it before counting too.
    warm = await loop.create_server(asyncio.Protocol, "127.0.0.1", 0)
    warm.close()
    await warm.wait_closed()
    before = open_fds()
    yield
    current = asyncio.current_task()

    def left() -> tuple[set[int], list[asyncio.Task[Any]], int]:
        tasks = [t for t in asyncio.all_tasks() if t is not current and not t.done()]
        return open_fds() - before, tasks, loop_connections(loop).watched

    for _ in range(20):  # closes finish within a few loop turns
        await asyncio.sleep(0)
        gc.collect()
        if left() == (set(), [], 0):
            break
        await asyncio.sleep(0.05)
    leaked, tasks, watched = left()
    assert not tasks, f"tasks left running: {tasks}"
    assert not leaked, f"file descriptors left open: {sorted(leaked)}"
    assert watched == 0, f"{watched} client entries left on the loop's tick"
