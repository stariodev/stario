"""`TestClient` keeps what tests observed in 5.9, now that it runs on `stario.Client`.

Each test is written from how apps use it.
"""

from __future__ import annotations

import asyncio
import importlib
import sys
import warnings

import pytest

from stario import App, Context, Route, Writer
from stario.cookies import set_cookie
from stario.http.client import ClientError
from stario.testing import TestClient


def test_testing_models_module_imports_cleanly() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        loaded = importlib.import_module("stario.testing.models")
        for name in (
            "ClientRequest",
            "TelemetryEvent",
            "TelemetryLink",
            "TelemetrySpan",
        ):
            assert hasattr(loaded, name), f"stario.testing.models.{name}"


@pytest.mark.parametrize(
    "module",
    [
        "stario.testing.cookies",
        "stario.testing.encode",
        "stario.testing.request",
        "stario.testing.types",
        "stario.testing.wire",
    ],
)
def test_removed_5_9_shim_modules_are_gone(module: str) -> None:
    sys.modules.pop(module, None)
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module(module)


def cookie_app() -> App:
    app = App()

    async def login(_c: Context, w: Writer) -> None:
        set_cookie(w, "session", "abc")
        w.empty()

    async def me(c: Context, w: Writer) -> None:
        w.json(dict(c.req.cookies.as_dict()))

    app.add(Route("GET /login"), login)
    app.add(Route("GET /me"), me)
    app.add(Route("GET //{sub}.example.com/me"), me)
    return app


async def test_client_cookies_is_a_mutable_dict() -> None:
    """engratia, nudgethis, kran and bench assign, update and delete cookies."""
    async with TestClient(cookie_app(), cookies={"theme": "dark"}) as client:
        await client.get("/login")
        cookies = client.cookies
        assert cookies == {"theme": "dark", "session": "abc"}
        assert isinstance(cookies, dict)
        cookies["session"] = "tampered"
        cookies.update({"extra": "1"})
        cookies.update(other="2")
        assert cookies.setdefault("theme", "light") == "dark"
        assert cookies.pop("other") == "2"
        del cookies["extra"]
        assert "session" in cookies
        assert cookies.get("missing") is None
        assert len(cookies) == 2
        assert sorted(cookies) == ["session", "theme"]
        assert dict(cookies) == {"theme": "dark", "session": "tampered"}
        assert (await client.get("/me")).json() == {
            "theme": "dark",
            "session": "tampered",
        }
        cookies.clear()
        assert (await client.get("/me")).json() == {}


async def test_cookies_go_to_every_host() -> None:
    """philomena sends its cookies with a `host` header of its own."""
    async with TestClient(cookie_app()) as client:
        await client.get("/login")
        response = await client.get("/me", headers={"host": "monitor.example.com"})
    assert response.json() == {"session": "abc"}
    assert response.url == "http://testserver/me"
    assert response.request.headers.get("host") == "monitor.example.com"


async def test_a_host_header_is_sent_as_given() -> None:
    seen: list[str | None] = []

    async def page(c: Context, w: Writer) -> None:
        seen.append(c.req.headers.get("host"))
        w.text("ok")

    app = App()
    app.add(Route("GET /"), page)
    async with TestClient(app) as client:
        await client.get("/", headers={"host": "not_a_valid.host"})
        await client.get("/", headers={"host": "  Example.COM:8080  "})
    assert seen == ["not_a_valid.host", "Example.COM:8080"]


async def test_redirects_keep_the_5_9_rules() -> None:
    async def go(c: Context, w: Writer) -> None:
        w.redirect(c.req.query.get("to") or "/seen", 302)

    async def seen(c: Context, w: Writer) -> None:
        w.json(
            {
                "method": c.req.method,
                "auth": c.req.headers.get("authorization"),
                "host": c.req.headers.get("host"),
            }
        )

    app = App()
    app.add(Route("PUT /go"), go)
    app.add(Route("GET /go"), go)
    app.add(Route("GET /seen"), seen)
    async with TestClient(app) as client:
        put = await client.put("/go", content=b"x")
        other = await client.get(
            "/go?to=http://elsewhere.test/seen",
            headers={"authorization": "Bearer t"},
        )
    assert put.json()["method"] == "GET"
    assert other.json() == {
        "method": "GET",
        "auth": "Bearer t",
        "host": "elsewhere.test",
    }


def stream_app() -> App:
    app = App()

    async def live(c: Context, w: Writer) -> None:
        w.headers.set("content-type", "text/event-stream")
        w.write_headers(200)
        # Two events in one write: a reader that stops after the first must
        # find the second on its next call.
        w.write(b"data: 1\n\ndata: 2\n\n")
        w.write(b"data: 3\n\n")
        await c.disconnect

    async def lines(_c: Context, w: Writer) -> None:
        w.write_headers(200)
        w.write(b"a\nb\nc")
        w.end(b"d\n")

    app.add(Route("GET /live"), live)
    app.add(Route("GET /lines"), lines)
    return app


async def test_a_stream_reads_in_several_goes() -> None:
    """bobowski-site breaks out of iter_events, then calls it again."""

    async def next_event(live) -> dict[str, str]:
        async for event in live.iter_events():
            return event
        raise AssertionError("the stream ended")

    async with (
        TestClient(stream_app()) as client,
        client.stream("GET", "/live") as live,
    ):
        assert await next_event(live) == {"data": "1"}
        assert await next_event(live) == {"data": "2"}
        assert await next_event(live) == {"data": "3"}

    async with (
        TestClient(stream_app()) as client,
        client.stream("GET", "/lines") as response,
    ):
        got = []
        async for line in response.iter_lines():
            got.append(line)
            break
        async for line in response.iter_lines():
            got.append(line)
        assert got == ["a", "b", "cd"]


async def test_two_readers_at_once_is_an_error() -> None:
    async with (
        TestClient(stream_app()) as client,
        client.stream("GET", "/live") as live,
    ):
        events = live.iter_events()
        assert await anext(events) == {"data": "1"}
        assert await anext(events) == {"data": "2"}
        assert await anext(events) == {"data": "3"}
        waiting = asyncio.ensure_future(anext(events))
        await asyncio.sleep(0)
        with pytest.raises(ClientError, match="Another reader"):
            await anext(live.iter_bytes())
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
