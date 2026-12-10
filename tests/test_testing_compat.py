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

# Every module path under stario.testing that 5.9.0 had, with its names.
FIVE_NINE = {
    "stario.testing.cookies": [
        "merge_cookie_jar",
        "parse_set_cookie_headers",
        "serialize_cookie_header",
    ],
    "stario.testing.encode": [
        "decode_content_encoding",
        "encode_request_body",
        "expand_pairs",
        "parse_response_cookies",
    ],
    "stario.testing.types": [
        "CookieMap",
        "FileData",
        "FileValue",
        "FormData",
        "FormValue",
        "HeaderMap",
        "QueryParamInput",
        "QueryScalar",
        "QueryValue",
    ],
    "stario.testing.models": [
        "ClientRequest",
        "TelemetryEvent",
        "TelemetryLink",
        "TelemetrySpan",
    ],
    "stario.testing.request": ["merge_headers", "prepare_request"],
    "stario.testing.wire": [
        "Exchange",
        "MemoryTransport",
        "ResponseReader",
        "open_exchange",
        "request_bytes",
    ],
}


# Deprecated in 5.10, removed in 6.0: they import and work, and warn.
DEPRECATED = {
    "stario.testing.cookies",
    "stario.testing.encode",
    "stario.testing.request",
    "stario.testing.types",
    "stario.testing.wire",
}


@pytest.mark.parametrize(("module", "names"), sorted(FIVE_NINE.items()))
def test_every_5_9_module_path_still_imports(module: str, names: list[str]) -> None:
    if module in DEPRECATED:
        sys.modules.pop(module, None)  # its import warns each time it runs
        with pytest.deprecated_call():
            loaded = importlib.import_module(module)
        for name in names:
            with pytest.deprecated_call(match=module.replace(".", r"\.")):
                assert hasattr(loaded, name), f"{module}.{name}"
        return
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        loaded = importlib.import_module(module)
        for name in names:
            assert hasattr(loaded, name), f"{module}.{name}"


def test_cookie_helpers_behave_as_in_5_9() -> None:
    """honorata and kran-fundament import these in their tests."""
    from stario.http.headers import Headers

    sys.modules.pop("stario.testing.cookies", None)
    with pytest.deprecated_call():
        from stario.testing.cookies import merge_cookie_jar, parse_set_cookie_headers

    assert parse_set_cookie_headers(["sid=abc; Path=/", "gone=; Max-Age=0"]) == {
        "sid": "abc"
    }
    jar = {"gone": "1", "old": "1"}
    headers = Headers()
    headers.add("set-cookie", "gone=; Max-Age=0")
    headers.add("set-cookie", "new=2")
    merge_cookie_jar(jar, headers)
    assert jar == {"old": "1", "new": "2"}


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
