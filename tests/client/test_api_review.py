"""Client and testing API fixes of the pre-tag audit.

The stall timer's name, typed shortcuts, decoding decided at the headers,
the five public errors, the status message without the body, QUERY on a
redirect, and the `TestClient` choices that keep 5.9.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import shutil
import subprocess
import sys
import warnings
from pathlib import Path
from typing import Any

import pytest

import stario.cookies
import stario.http.client as client_package
from stario import App, Context, Route, Writer
from stario.http.client import (
    Client,
    ClientError,
    CookieJar,
    Request,
    Response,
    StatusError,
    Transport,
)
from stario.http.headers import Headers
from stario.testing import TestClient
from tests.client.net import Raw, ok, read_request, serve_raw, settle

# -- 2. the stall timer ------------------------------------------------------------


OLD: Any = {"idle_timeout": 1.0}  # the 5.10-draft name, gone


def test_the_stall_timeout_replaces_the_idle_timeout() -> None:
    for call in (
        lambda: Client(**OLD),
        lambda: Client().stream("GET", "http://x/", **OLD),
        lambda: Client().build_request("GET", "http://x/", **OLD),
        lambda: Request("GET", "http://x/", **OLD),
    ):
        with pytest.raises(TypeError, match="idle_timeout"):
            call()
    assert Client(stall_timeout=2.0).stall_timeout == 2.0
    assert Request("GET", "http://x/", stall_timeout=3.0).stall_timeout == 3.0
    for method in (Client.request, Client.stream, Client.build_request):
        assert "stall_timeout" in inspect.signature(method).parameters
    # 5.9's TestClient never had the argument: nothing to alias.
    assert "idle_timeout" not in inspect.signature(TestClient.__init__).parameters


async def test_request_takes_a_stall_timeout_and_the_error_says_stall() -> None:
    async def stalls(raw: Raw, reader: asyncio.StreamReader, writer: Any) -> None:
        await read_request(reader)
        writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: 10\r\n\r\nab")
        await writer.drain()
        await reader.read()

    async with serve_raw(stalls) as raw, Client(base_url=raw.base) as api:
        with pytest.raises(TimeoutError, match=r"\(stall_timeout\)"):
            await api.get("/", stall_timeout=0.5)


# -- 3. typed shortcuts --------------------------------------------------------------


def test_the_shortcut_keywords_match_request() -> None:
    """`RequestKeywords` (typing only) lists exactly the keywords of `request`."""
    import stario.http.client._client as module

    tree = ast.parse(Path(module.__file__).read_text())
    typed: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "RequestKeywords":
            typed = {
                item.target.id
                for item in node.body
                if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name)
            }
    keywords = {
        name
        for name, p in inspect.signature(Client.request).parameters.items()
        if p.kind is inspect.Parameter.KEYWORD_ONLY
    }
    assert typed == keywords
    assert "RequestKeywords" not in vars(module)  # no runtime cost: typing only
    for name in ("get", "post", "put", "patch", "delete", "head", "options", "query"):
        assert "RequestKeywords" in inspect.getsource(getattr(Client, name))


def test_a_wrong_keyword_is_a_type_error(tmp_path: Path) -> None:
    binary = Path(sys.executable).parent / "pyrefly"
    if not binary.exists() and shutil.which("pyrefly") is None:
        pytest.skip("pyrefly is not installed")
    src = Path(client_package.__file__).resolve().parents[3]
    good = tmp_path / "good.py"
    good.write_text(
        "from stario import Client\n\n\nasync def f(c: Client) -> None:\n"
        "    await c.get('/', timeout=3, stall_timeout=2.0)\n"
        "    await c.post('/', json={}, params={'a': 'b'})\n"
    )
    bad = tmp_path / "bad.py"
    bad.write_text(
        "from stario import Client\n\n\nasync def f(c: Client) -> None:\n"
        "    await c.get('/', timout=3)\n"
        "    await c.put('/', idle_timeout=1.0)\n"
    )
    exe = str(binary) if binary.exists() else str(shutil.which("pyrefly"))

    def check(path: Path) -> str:
        done = subprocess.run(
            [exe, "check", "--search-path", str(src), str(path)],
            capture_output=True,
            text=True,
            cwd=tmp_path,
            timeout=120,
        )
        return done.stdout

    assert "ERROR" not in check(good)
    out = check(bad)
    assert out.count("unexpected-keyword") == 2


# -- 4. decoding is decided at the headers ---------------------------------------------


def _gzip_reply(method: bytes, status: bytes, body: bytes) -> Any:
    async def handler(raw: Raw, reader: asyncio.StreamReader, writer: Any) -> None:
        await read_request(reader)
        writer.write(
            b"HTTP/1.1 " + status + b"\r\ncontent-encoding: gzip\r\n"
            b"content-length: %d\r\n\r\n" % len(body) + body
        )
        await writer.drain()
        await reader.read()

    return handler


async def test_an_empty_gzip_body_is_decided_at_the_headers() -> None:
    async with (
        serve_raw(_gzip_reply(b"GET", b"200 OK", b"")) as raw,
        Client(base_url=raw.base) as api,
    ):
        r = await api.get("/")
        assert r.content == b""  # an empty body never fails to decode
        assert r.decoded_from == "gzip"
        assert "content-encoding" not in r.headers
        assert "content-length" not in r.headers


async def test_head_204_and_304_keep_their_headers() -> None:
    for method, status in (
        ("HEAD", b"200 OK"),
        ("GET", b"204 No Content"),
        ("GET", b"304 Not Modified"),
    ):
        async with (
            serve_raw(_gzip_reply(method.encode(), status, b"")) as raw,
            Client(base_url=raw.base) as api,
        ):
            r = await api.request(method, "/")
            assert r.decoded_from is None
            assert r.headers.get("content-encoding") == "gzip"


async def test_testclient_keeps_content_encoding_on_an_empty_body() -> None:
    app = App()

    async def empty(c: Context, w: Writer) -> None:
        w.headers.set("content-encoding", "gzip")
        w.respond(b"", b"text/plain", 200)

    app.add(Route("GET /"), empty)
    async with TestClient(app) as client:
        r = await client.get("/")
    assert r.headers.get("content-encoding") == "gzip"


# -- 5. and 6. the public names -----------------------------------------------------------


def test_merge_headers_and_foreign_loop_error_are_not_public() -> None:
    for name in ("merge_headers", "ForeignLoopError"):
        assert name not in client_package.__all__
        with pytest.raises(AttributeError):
            getattr(client_package, name)
    errors = {
        n
        for n in client_package.__all__
        if n.endswith("Error") or n == "ResponseTooLarge"
    }
    assert errors == {
        "ClientError",
        "ConnectError",
        "ProtocolError",
        "ResponseTooLarge",
        "StatusError",
    }  # five, with the builtin TimeoutError


def test_the_private_foreign_loop_error_is_still_a_client_error() -> None:
    from stario.http.client._errors import _ForeignLoopError, foreign_loop_error

    assert issubclass(_ForeignLoopError, ClientError)
    assert isinstance(foreign_loop_error(), ClientError)


def test_the_request_module_message_gives_the_loop_in_words() -> None:
    sys.modules.pop("stario.testing.request", None)
    import importlib

    with pytest.warns(DeprecationWarning, match="deprecated") as caught:
        importlib.import_module("stario.testing.request")
    assert "request.headers.set(name, value)" in str(caught[0].message)
    assert "merge_headers" not in str(caught[0].message)


@pytest.mark.parametrize("module", ["cookies", "encode"])
def test_the_set_cookie_advice_names_morsels_from_lines(module: str) -> None:
    import importlib

    sys.modules.pop(f"stario.testing.{module}", None)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        mod = importlib.import_module(f"stario.testing.{module}")
    with pytest.warns(DeprecationWarning, match="deprecated") as caught:
        mod.parse_set_cookie_headers(["a=1"])
    text = str(caught[-1].message)
    assert "response.cookies" in text
    assert "stario.cookies.morsels_from_lines" in text
    assert "m.value for name, m in" in text


def test_stario_cookies_does_not_expose_cookie_pair() -> None:
    assert not hasattr(stario.cookies, "cookie_pair")
    assert "cookie_pair" not in dir(stario.cookies)
    assert hasattr(stario.cookies, "morsels_from_lines")


def test_the_public_suffix_is_keyword_only() -> None:
    with pytest.raises(TypeError):
        CookieJar(lambda d: False)  # type: ignore[misc]
    CookieJar(public_suffix=lambda d: False)


# -- 7. the status message ----------------------------------------------------------------------


async def test_the_status_error_never_carries_the_body_but_testclient_does() -> None:
    async def handler(raw: Raw, reader: asyncio.StreamReader, writer: Any) -> None:
        await read_request(reader)
        body = b"bad token sk-secret-123"
        writer.write(
            b"HTTP/1.1 401 Unauthorized\r\ncontent-length: %d\r\n\r\n" % len(body)
            + body
        )
        await writer.drain()
        await reader.read()

    async with serve_raw(handler) as raw, Client(base_url=raw.base) as api:
        r = await api.get("/")
        with pytest.raises(StatusError) as caught:
            r.raise_for_status()
    assert str(caught.value) == "401 Unauthorized"
    assert "sk-secret" not in str(caught.value)
    assert caught.value.response.text == "bad token sk-secret-123"

    app = App()

    async def deny(c: Context, w: Writer) -> None:
        w.text("bad token sk-secret-123", status=401)

    app.add(Route("GET /"), deny)
    async with TestClient(app) as client:
        response = await client.get("/")
        with pytest.raises(StatusError) as caught:
            response.raise_for_status()
    assert str(caught.value) == "401 Unauthorized: bad token sk-secret-123"


# -- 8. QUERY on a redirect ----------------------------------------------------------------------


class Seen:
    def __init__(self, status: int) -> None:
        self.status = status
        self.requests: list[Request] = []

    async def __call__(self, request: Request) -> Response:
        self.requests.append(request)
        if len(self.requests) == 1:
            headers = Headers()
            headers.set("location", "/next")
            return Response(self.status, headers, request=request, content=b"")
        return Response(200, Headers(), request=request, content=b"done")


@pytest.mark.parametrize(
    ("status", "method", "body"),
    [(301, "QUERY", b"q"), (302, "QUERY", b"q"), (303, "GET", None)],
)
async def test_query_keeps_its_method_and_bytes_body_on_301_and_302(
    status: int, method: str, body: bytes | None
) -> None:
    seen = Seen(status)
    async with Client(
        base_url="https://api.test", transport=seen, follow_redirects=True
    ) as api:
        await api.query("/start", content=b"q", headers={"content-type": "text/plain"})
    second = seen.requests[1]
    assert (second.method, second.content) == (method, body)
    if body is not None:
        assert second.headers.get("content-type") == "text/plain"


async def test_a_query_is_retried_on_a_dead_reused_connection() -> None:
    async def handler(raw: Raw, reader: asyncio.StreamReader, writer: Any) -> None:
        raw.requests.append(await read_request(reader))
        writer.write(ok(b"first"))
        await writer.drain()
        raw.requests.append(await read_request(reader))

    async with serve_raw(handler) as raw, Client(base_url=raw.base) as api:
        await api.query("/a", content=b"1")
        assert (await api.query("/b", content=b"2")).text == "first"
        assert raw.connections == 2
        await settle(1)


# -- 12. TestClient reads base_url and max_redirects on every request ----------------------------


async def test_testclient_reads_base_url_and_max_redirects_on_each_request() -> None:
    app = App()

    async def loop(c: Context, w: Writer) -> None:
        w.redirect(f"/loop?n={int(c.req.query.get('n', '0')) + 1}", 302)

    async def who(c: Context, w: Writer) -> None:
        w.text(c.req.headers.get("host") or "")

    app.add(Route("GET /loop"), loop)
    app.add(Route("GET /who"), who)
    async with TestClient(app) as client:
        assert (await client.get("/who")).text == "testserver"
        client.base_url = "http://other.test"
        assert (await client.get("/who")).text == "other.test"
        client.max_redirects = 2
        with pytest.raises(ClientError, match="limit of 2"):
            await client.get("/loop")
        client.max_redirects = 3
        with pytest.raises(ClientError, match="limit of 3"):
            await client.get("/loop")


def test_a_transport_is_still_built_with_the_documented_defaults() -> None:
    assert Transport().max_idle_connections_per_host == 100
