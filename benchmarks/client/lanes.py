"""One small interface per client library.

A lane wraps one library the way that library documents itself: one
long-lived client, TLS verified against the generated certificate, a pool
sized for the load (100 connections on HTTP/1.1). Every lane has the same
five methods, and each returns plain numbers so the harness never touches a
library type:

    await lane.open(base_url, ca_file)       build the client (no connection yet)
    await lane.get(path)        -> (status, body_bytes)
    await lane.first_byte(path) -> (seconds until the response head, status, body_bytes)
    await lane.events(path)     -> (status, number_of_events)
    await lane.hold(path)       -> async close function; returns once the first event arrived
    await lane.close()

After ``first_byte`` or ``hold``, ``seen`` is the protocol the library reports;
the harness checks it against the protocol the lane is meant to measure.
"""

from __future__ import annotations

import importlib.metadata
import ssl
import time
from collections.abc import Awaitable, Callable

POOL = 200  # connections a lane may open; above the 100 workers the harness runs


class Lane:
    name: str
    package: str  # distribution name, for the version in the report
    http2: bool = False
    seen: str = ""  # protocol of the last streamed response: "h1" or "h2"

    @classmethod
    def available(cls) -> str | None:
        """None when the library imports, else the reason it does not."""
        raise NotImplementedError

    @classmethod
    def version(cls) -> str:
        return importlib.metadata.version(cls.package)

    async def open(self, base_url: str, ca_file: str | None) -> None: ...
    async def close(self) -> None: ...
    async def get(self, path: str) -> tuple[int, int]: ...
    async def first_byte(self, path: str) -> tuple[float, int, int]: ...
    async def events(self, path: str) -> tuple[int, int]: ...
    async def hold(self, path: str) -> Callable[[], Awaitable[None]]: ...


def tls_context(ca_file: str | None) -> ssl.SSLContext | None:
    """Verification stays on: the throwaway certificate is the only CA."""
    return ssl.create_default_context(cafile=ca_file) if ca_file else None


# The headers every lane sends, so the server's work is the same for all.
HEADERS = {"accept-encoding": "identity", "user-agent": "stario-client-bench"}


class HttpxLane(Lane):
    package = "httpx"

    def __init__(self, http2: bool):
        self.http2 = http2
        self.name = "httpx h2" if http2 else "httpx h1"

    @classmethod
    def available(cls):
        try:
            import h2  # noqa: F401
            import httpx  # noqa: F401
        except ImportError as exc:
            return f"{exc}: run with --with 'httpx[http2]'"
        return None

    async def open(self, base_url, ca_file):
        import httpx

        # http1=False in cleartext is httpx's way to ask for prior knowledge.
        https = base_url.startswith("https")
        self.client = httpx.AsyncClient(
            base_url=base_url,
            http1=not (self.http2 and not https),
            http2=self.http2,
            verify=tls_context(ca_file) if https else True,
            headers=HEADERS,
            timeout=30.0,
            limits=httpx.Limits(max_connections=POOL, max_keepalive_connections=POOL),
        )

    async def close(self):
        await self.client.aclose()

    async def get(self, path):
        r = await self.client.get(path)
        return r.status_code, len(r.content)

    async def first_byte(self, path):
        t0 = time.perf_counter()
        async with self.client.stream("GET", path) as r:
            dt = time.perf_counter() - t0
            n = sum([len(c) async for c in r.aiter_raw()])
            self.seen = "h2" if r.http_version == "HTTP/2" else "h1"
            return dt, r.status_code, n

    async def events(self, path):
        # Neither httpx nor aiohttp parses SSE: read lines, count the events (the
        # same minimal parse in both lanes; httpx-sse does about this much).
        n = 0
        async with self.client.stream("GET", path) as r:
            pending = False
            async for line in r.aiter_lines():
                if line.startswith("data:"):
                    pending = True
                elif not line and pending:  # a blank line ends an event
                    n += 1
                    pending = False
            return r.status_code, n

    async def hold(self, path):
        cm = self.client.stream("GET", path)
        r = await cm.__aenter__()
        lines = r.aiter_lines()
        async for line in lines:
            if line.startswith("data:"):
                break
        else:
            raise RuntimeError("hold stream ended before its first event")
        self.seen = "h2" if r.http_version == "HTTP/2" else "h1"

        async def close():
            await cm.__aexit__(None, None, None)

        return close



class AiohttpLane(Lane):
    name = "aiohttp h1"
    package = "aiohttp"

    @classmethod
    def available(cls):
        try:
            import aiohttp  # noqa: F401
        except ImportError as exc:
            return f"{exc}: run with --with aiohttp"
        return None

    async def open(self, base_url, ca_file):
        import aiohttp

        connector = aiohttp.TCPConnector(
            limit=POOL, ssl=tls_context(ca_file) if base_url.startswith("https") else None
        )
        self.session = aiohttp.ClientSession(
            base_url, connector=connector, headers=HEADERS,
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=30),
        )

    async def close(self):
        await self.session.close()

    async def get(self, path):
        async with self.session.get(path) as r:
            body = await r.read()
            return r.status, len(body)

    async def first_byte(self, path):
        t0 = time.perf_counter()
        async with self.session.get(path) as r:
            dt = time.perf_counter() - t0
            body = await r.read()
            self.seen = "h1" if (r.version.major, r.version.minor) == (1, 1) else "other"
            return dt, r.status, len(body)

    async def events(self, path):
        n = 0
        async with self.session.get(path) as r:
            pending = False
            async for line in r.content:
                if line.startswith(b"data:"):
                    pending = True
                elif line == b"\n" and pending:  # a blank line ends an event
                    n += 1
                    pending = False
            return r.status, n

    async def hold(self, path):
        r = await self.session.get(path)
        self.seen = "h1" if (r.version.major, r.version.minor) == (1, 1) else "other"
        async for line in r.content:
            if line.startswith(b"data:"):
                break
        else:
            raise RuntimeError("hold stream ended before its first event")

        async def close():
            r.close()

        return close



class StarioLane(Lane):
    package = "stario"

    def __init__(self, http2: bool):
        self.http2 = http2
        self.name = "stario h2" if http2 else "stario h1"

    @classmethod
    def available(cls):
        try:
            from stario import Client  # noqa: F401
        except ImportError as exc:
            return f"`from stario import Client` fails ({exc}); the client is not built yet"
        return None

    async def open(self, base_url, ca_file):
        from stario import Client

        try:
            from stario import Transport
        except ImportError:
            from stario.client import Transport
        from stario.http.client import tls_context as stario_tls_context

        cleartext = not base_url.startswith("https")
        # `async with Client(...)` is the documented form (design, section 3).
        # A private CA starts from the client's own context (it carries the
        # ALPN list; a bare ssl context offers none, which means HTTP/1.1).
        self._ctx = Client(
            base_url=base_url,
            headers=HEADERS,
            timeout=30.0,
            transport=Transport(
                tls=(
                    stario_tls_context(cafile=ca_file, http2=self.http2)
                    if ca_file
                    else None
                ),
                http2=self.http2,
                cleartext_http2=self.http2 and cleartext,
            ),
        )
        self.client = await self._ctx.__aenter__()

    async def close(self):
        await self._ctx.__aexit__(None, None, None)

    async def get(self, path):
        r = await self.client.get(path)
        return r.status_code, len(r.content)

    async def first_byte(self, path):
        t0 = time.perf_counter()
        async with self.client.stream("GET", path) as r:
            dt = time.perf_counter() - t0
            n = len(await r.body())
            self.seen = "h2" if "2" in str(r.http_version) else "h1"
            return dt, r.status_code, n

    async def events(self, path):
        n = 0
        async with self.client.stream("GET", path) as r:
            async for _ in r.iter_events():
                n += 1
            return r.status_code, n

    async def hold(self, path):
        cm = self.client.stream("GET", path)
        r = await cm.__aenter__()
        self.seen = "h2" if "2" in str(r.http_version) else "h1"
        async for _ in r.iter_events():
            break
        else:
            raise RuntimeError("hold stream ended before its first event")

        async def close():
            await cm.__aexit__(None, None, None)

        return close



def all_lanes() -> list[Lane]:
    return [HttpxLane(False), HttpxLane(True), AiohttpLane(), StarioLane(False), StarioLane(True)]
