"""`TestClient` is a `Client` on `AppTransport`: what that adds for tests."""

from __future__ import annotations

import asyncio
import contextlib

import pytest

from stario import App, Context, Route, Writer
from stario.cookies import set_cookie
from stario.http.client import AppTransport, Client, ClientError, Response
from stario.http.compression import CompressionConfig
from stario.testing import TestClient, TestResponse, TestStreamResponse


async def test_responses_are_client_responses_with_a_span_id() -> None:
    async def page(_c: Context, w: Writer) -> None:
        w.redirect("/final", 302)

    async def final(_c: Context, w: Writer) -> None:
        w.text("done")

    app = App()
    app.add(Route("GET /"), page)
    app.add(Route("GET /final"), final)
    async with TestClient(app) as client:
        response = await client.get("/")
        async with client.stream("GET", "/final") as streamed:
            assert isinstance(streamed, TestStreamResponse)
            assert isinstance(streamed, Response)
            assert await streamed.body() == b"done"
            stream_span = streamed.span_id
    assert isinstance(response, TestResponse)
    assert isinstance(response, Response)
    assert isinstance(response.history[0], TestResponse)
    spans = [client.tracer.get_span(r.span_id) for r in (*response.history, response)]
    assert [s.attributes["request.path"] for s in spans if s] == ["/", "/final"]
    assert client.tracer.get_span(stream_span) is not None
    assert [e.response for e in client.exchanges] == [response.history[0], response]


async def test_the_cookie_jar_reads_as_a_mapping() -> None:
    async def login(_c: Context, w: Writer) -> None:
        set_cookie(w, "session", "abc")
        set_cookie(w, "__Host-s", "x", secure=True)
        w.empty()

    async def me(c: Context, w: Writer) -> None:
        w.json(dict(c.req.cookies.as_dict()))

    app = App()
    app.add(Route("GET /login"), login)
    app.add(Route("GET /me"), me)
    async with TestClient(app, cookies={"theme": "dark"}) as client:
        await client.get("/login")
        assert dict(client.cookies) == {
            "theme": "dark",
            "session": "abc",
            "__Host-s": "x",
        }
        assert client.cookies["session"] == "abc"
        # The in-memory channel counts as secure, as localhost does in browsers.
        seen = (await client.get("/me")).json()
    assert seen == {"theme": "dark", "session": "abc", "__Host-s": "x"}


async def test_a_stream_is_decoded_as_it_arrives() -> None:
    async def page(_c: Context, w: Writer) -> None:
        w.text("z" * 5000)

    app = App()
    app.add(Route("GET /"), page)
    async with (
        TestClient(app, compression=CompressionConfig(min_size=1)) as client,
        client.stream("GET", "/", headers={"accept-encoding": "br"}) as response,
    ):
        assert response.decoded_from == "br"
        assert response.headers.get("content-encoding") is None
        assert b"".join([p async for p in response.iter_bytes()]) == b"z" * 5000


async def test_an_app_calls_a_fake_vendor_through_a_client() -> None:
    """The case AppTransport is public for: the vendor is an app with handlers."""

    async def quote(c: Context, w: Writer) -> None:
        w.json({"price": 42, "key": c.req.headers.get("x-api-key")})

    vendor = App()
    vendor.add(Route("GET /v1/quote"), quote)

    async def bootstrap(app: App, span):
        async with Client(
            base_url="https://api.vendor.test",
            headers={"x-api-key": "secret"},
            transport=AppTransport(vendor),
        ) as api:

            async def price(_c: Context, w: Writer) -> None:
                w.json((await api.get("/v1/quote")).raise_for_status().json())

            app.add(Route("GET /price"), price)
            yield

    async with TestClient(bootstrap) as client:
        response = await client.get("/price")
    assert response.json() == {"price": 42, "key": "secret"}


@pytest.mark.timeout(60)
async def test_exit_reports_a_handler_that_ignores_cancellation() -> None:
    """The handler's span never closes; the exit still ends, and says why."""
    stop = asyncio.Event()

    async def stubborn(_c: Context, w: Writer) -> None:
        w.write_headers(200)
        w.write(b"x")
        while not stop.is_set():
            with contextlib.suppress(asyncio.CancelledError):  # ignores cancellation
                await asyncio.sleep(1)

    app = App()
    app.add(Route("GET /"), stubborn)
    client = TestClient(app, request_timeout=1.0, shutdown_timeout=0.5)

    async def read_once() -> None:
        async with client.stream("GET", "/") as response:
            assert await anext(response.iter_bytes()) == b"x"

    async def use() -> None:
        async with client:
            with pytest.raises(ClientError, match="ignored cancellation"):
                await read_once()

    loop = asyncio.get_running_loop()
    start = loop.time()
    with pytest.raises(RuntimeError, match="still running") as info:
        await use()
    assert loop.time() - start < 30
    assert "span" in str(info.value)
    shutdown = client.tracer.find_span("server.shutdown")
    assert shutdown is not None
    assert client.tracer.get_events(shutdown.id, name="server.shutdown.still_running")
    # Let the stubborn handler end; its span closes into the tracer.
    with client.tracer:
        stop.set()
        await asyncio.sleep(1.5)
