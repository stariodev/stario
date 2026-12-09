"""What 5.10 deprecates in `stario.testing`, and the 5.9 behaviour it keeps.

Each deprecated path keeps its 5.9 output, warns at the test's own line
with what 6.0 does and what to write instead, and goes in 6.0. A test that
uses `TestClient` the normal way sees no warning.
"""

from __future__ import annotations

import asyncio
import dataclasses
import importlib
import sys
import time
import warnings
from collections.abc import Iterable

import pytest

from stario import App, Context, Route, Writer
from stario.datastar import SSE
from stario.http.client import ClientError, ProtocolError, StatusError
from stario.testing import TestClient, TestResponse, TestStreamResponse
from stario.testing._events59 import DIFFERS, Events59, parse_event

MiB = 1024 * 1024


def sse_app(pieces: dict[str, Iterable[bytes]]) -> App:
    """`GET /<name>` writes each piece of `pieces[name]` as its own chunk."""
    app = App()

    async def stream(c: Context, w: Writer) -> None:
        w.headers.set("content-type", "text/event-stream")
        for piece in pieces[c.req.path.strip("/")]:
            w.write(piece)
            await asyncio.sleep(0)

    for name in pieces:
        app.add(Route(f"GET /{name}"), stream)
    return app


async def read(
    pieces: Iterable[bytes], **kwargs: object
) -> tuple[list[list[tuple[str, str]]], list[warnings.WarningMessage]]:
    """The events (as item lists, so key order counts) and the warnings."""
    app = sse_app({"s": list(pieces)})
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        async with TestClient(app) as client, client.stream("GET", "/s") as s:
            events = [list(e.items()) async for e in s.iter_events(**kwargs)]  # type: ignore[arg-type]
    return events, [w for w in caught if w.category is DeprecationWarning]


# -- stario.testing.wire and stario.testing.request -------------------------------


@pytest.mark.parametrize(
    ("module", "name"),
    [
        ("stario.testing.wire", "ResponseReader"),
        ("stario.testing.wire", "request_bytes"),
        ("stario.testing.request", "prepare_request"),
        ("stario.testing.request", "merge_headers"),
    ],
)
def test_the_5_9_modules_warn_on_import_and_on_each_name(
    module: str, name: str
) -> None:
    sys.modules.pop(module, None)
    with pytest.warns(DeprecationWarning, match="Removed in 6.0") as imported:
        loaded = importlib.import_module(module)
    assert imported[0].filename == __file__
    with pytest.warns(DeprecationWarning, match=module.replace(".", r"\.")) as used:
        value = getattr(loaded, name)
    assert callable(value)
    assert used[0].filename == __file__


# -- stario.testing.cookies, .encode and .types ------------------------------------

# (module, name, what its warning tells the caller to use instead)
NAMED = [
    ("cookies", "merge_cookie_jar", "client.cookies"),
    ("cookies", "parse_set_cookie_headers", "response.cookies"),
    ("cookies", "serialize_cookie_header", "no replacement"),
    ("encode", "decode_content_encoding", "no replacement"),
    ("encode", "encode_request_body", "build_request"),
    ("encode", "expand_pairs", "build_request"),
    ("encode", "parse_response_cookies", "response.cookies"),
    ("encode", "_encode_multipart", "no replacement"),
    ("encode", "_quote_disposition", "no replacement"),
    *[
        ("types", name, "no public replacement")
        for name in (
            "CookieMap",
            "FileData",
            "FileValue",
            "FormData",
            "FormValue",
            "HeaderMap",
            "QueryParamInput",
            "QueryScalar",
            "QueryValue",
        )
    ],
]


@pytest.mark.parametrize(("short", "name", "instead"), NAMED)
def test_each_name_warns_at_the_callers_line_with_its_replacement(
    short: str, name: str, instead: str
) -> None:
    module = f"stario.testing.{short}"
    sys.modules.pop(module, None)
    with pytest.warns(DeprecationWarning, match="Removed in 6.0") as imported:
        loaded = importlib.import_module(module)
    assert {w.filename for w in imported} == {__file__}
    with pytest.warns(DeprecationWarning, match=r"stario\.testing") as used:
        getattr(loaded, name)
    assert str(used[0].message).startswith(f"{module}.{name} is deprecated")
    assert instead in str(used[0].message)
    assert str(used[0].message).endswith("Removed in 6.0.")
    assert {w.filename for w in used} == {__file__}


def test_a_from_import_warns_at_the_import_line() -> None:
    sys.modules.pop("stario.testing.cookies", None)
    with pytest.warns(DeprecationWarning, match=r"stario\.testing") as caught:
        from stario.testing.cookies import parse_set_cookie_headers  # noqa: F401
    assert len(caught) == 2  # the module, then the name
    assert {w.filename for w in caught} == {__file__}


def test_an_unknown_name_is_an_attribute_error() -> None:
    sys.modules.pop("stario.testing.types", None)
    with pytest.warns(DeprecationWarning, match=r"stario\.testing"):
        loaded = importlib.import_module("stario.testing.types")
    with pytest.raises(AttributeError, match="no attribute 'Nope'"):
        loaded.Nope  # noqa: B018
    assert "FormData" in dir(loaded)


def test_the_cookie_helpers_keep_their_5_9_behaviour() -> None:
    from stario.http.headers import Headers

    sys.modules.pop("stario.testing.cookies", None)
    with pytest.warns(DeprecationWarning, match=r"stario\.testing"):
        cookies = importlib.import_module("stario.testing.cookies")
    with pytest.warns(DeprecationWarning, match=r"stario\.testing"):
        parse = cookies.parse_set_cookie_headers
    with pytest.warns(DeprecationWarning, match=r"stario\.testing"):
        serialize = cookies.serialize_cookie_header
    with pytest.warns(DeprecationWarning, match=r"stario\.testing"):
        merge = cookies.merge_cookie_jar
    assert parse(["sid=abc; Path=/", "gone=; Max-Age=0"]) == {"sid": "abc"}
    assert serialize({"x": "a;b", "y": "2"}) == 'x="a\\073b"; y=2'
    jar = {"gone": "1", "old": "1"}
    headers = Headers()
    headers.add("set-cookie", "gone=; Max-Age=0")
    headers.add("set-cookie", "new=2")
    merge(jar, headers)
    assert jar == {"old": "1", "new": "2"}


def test_the_encode_and_types_names_keep_their_5_9_behaviour() -> None:
    import zlib

    from stario.http.headers import Headers

    for short in ("encode", "types"):
        sys.modules.pop(f"stario.testing.{short}", None)
    with pytest.warns(DeprecationWarning, match=r"stario\.testing"):
        encode = importlib.import_module("stario.testing.encode")
    with pytest.warns(DeprecationWarning, match=r"stario\.testing"):
        types = importlib.import_module("stario.testing.types")
    with pytest.warns(DeprecationWarning, match=r"stario\.testing"):
        decode = encode.decode_content_encoding
    with pytest.warns(DeprecationWarning, match=r"stario\.testing"):
        parse = encode.parse_response_cookies
    with pytest.warns(DeprecationWarning, match=r"stario\.testing"):
        pairs = encode.expand_pairs
    with pytest.warns(DeprecationWarning, match=r"stario\.testing"):
        body = encode.encode_request_body
    with pytest.warns(DeprecationWarning, match=r"stario\.testing"):
        form = types.FormData
    assert form is not None
    assert decode(zlib.compress(b"hi"), "deflate") == b"hi"
    assert decode(b"", "gzip") == b""
    headers = Headers()
    headers.add("set-cookie", "a=1; Path=/")
    assert parse(headers) == {"a": "1"}
    assert callable(pairs)
    assert callable(body)


async def test_testclient_and_stario_do_not_warn_about_themselves() -> None:
    code = (
        "import warnings; warnings.simplefilter('error', DeprecationWarning)\n"
        "import asyncio\n"
        "from stario import App, Route\n"
        "from stario.testing import TestClient\n"
        "from stario.testing import _request, _encode, _cookies, _types\n"
        "async def go():\n"
        "    app = App()\n"
        "    async def h(c, w): w.text('x')\n"
        "    app.add(Route('GET /'), h)\n"
        "    async with TestClient(app) as c:\n"
        "        (await c.get('/', cookies={'a': 'b'})).raise_for_status()\n"
        "asyncio.run(go())\n"
    )
    import subprocess

    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr


def test_the_warnings_name_the_replacement() -> None:
    sys.modules.pop("stario.testing.wire", None)
    sys.modules.pop("stario.testing.request", None)
    with pytest.warns(DeprecationWarning, match="Removed in 6.0") as wire:
        importlib.import_module("stario.testing.wire")
    with pytest.warns(DeprecationWarning, match="Removed in 6.0") as request:
        importlib.import_module("stario.testing.request")
    assert "AppTransport" in str(wire[0].message)
    assert "TestClient" in str(wire[0].message)
    assert "build_request" in str(request[0].message)
    assert "request.headers.set(name, value)" in str(request[0].message)


def test_the_package_attribute_warns_at_the_callers_line() -> None:
    import stario.testing

    sys.modules.pop("stario.testing.wire", None)
    vars(stario.testing).pop("wire", None)
    with pytest.warns(DeprecationWarning, match="stario.testing.wire") as caught:
        stario.testing.wire.ResponseReader  # noqa: B018
    assert {w.filename for w in caught} == {__file__}


async def test_normal_testclient_use_does_not_warn() -> None:
    app = App()

    async def home(c: Context, w: Writer) -> None:
        w.headers.add("set-cookie", "a=1")
        w.text("hello")

    async def events(c: Context, w: Writer) -> None:
        sse = SSE(w)
        sse.patch_signals({"n": 1})
        sse.patch_signals({"n": 2})

    app.add(Route("GET /"), home)
    app.add(Route("GET /events"), events)
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        for kept in ("models",):
            importlib.import_module(f"stario.testing.{kept}")

        async with TestClient(app) as client:
            r = await client.get("/")
            r.raise_for_status()
            assert r.text == "hello"
            assert client.cookies == {"a": "1"}
            async with client.stream("GET", "/events") as s:
                got = [e async for e in s.iter_events()]
    assert [e["event"] for e in got] == ["datastar-patch-signals"] * 2


# -- iter_events: the 5.9 output, a warning where 6.0 differs ---------------------

# The review's table: (what the handler writes, the 5.9 output, the 6.0 output).
TABLE = {
    "ping": (
        [b": ping\n\n", b"data: 1\n\n"],
        [[], [("data", "1")]],
        [[("data", "1")]],
    ),
    "id carries over": (
        [b"id: 7\ndata: a\n\n", b"data: b\n\n"],
        [[("id", "7"), ("data", "a")], [("data", "b")]],
        [[("data", "a"), ("id", "7")], [("data", "b"), ("id", "7")]],
    ),
    "event with no data": (
        [b"event: bare\n\n", b"data: x\n\n"],
        [[("event", "bare")], [("data", "x")]],
        [[("data", "x")]],
    ),
    "two spaces": (
        [b"data:  two spaces\n\n"],
        [[("data", "two spaces")]],
        [[("data", " two spaces")]],
    ),
    "key order": (
        [b"id: 1\nevent: e\ndata: d\n\n"],
        [[("id", "1"), ("event", "e"), ("data", "d")]],
        [[("event", "e"), ("data", "d"), ("id", "1")]],
    ),
    "a ping last": (
        [b"data: 1\n\n", b": \n\n"],
        [[("data", "1")], []],
        [[("data", "1")]],
    ),
    "continuation line": (
        [b"data: a\n b\n\n"],
        [[("data", "ab")]],
        [[("data", "a")]],
    ),
    "a CR alone": (
        [b"data: a\r\rdata: b\n\n"],
        [[("data", "a\r\rdata: b")]],
        [[("data", "a")], [("data", "b")]],
    ),
}


@pytest.mark.parametrize("case", sorted(TABLE))
async def test_5_9_output_and_one_warning_where_6_0_differs(case: str) -> None:
    pieces, five_nine, _ = TABLE[case]
    events, caught = await read(pieces)
    assert events == five_nine
    assert [str(w.message) for w in caught] == [DIFFERS]
    assert caught[0].filename == __file__
    assert 'rules="whatwg"' in DIFFERS
    assert "6.0" in DIFFERS


@pytest.mark.parametrize("case", sorted(TABLE))
async def test_rules_whatwg_reads_by_6_0_without_a_warning(case: str) -> None:
    pieces, _, six = TABLE[case]
    events, caught = await read(pieces, rules="whatwg")
    assert events == six
    assert caught == []


@pytest.mark.parametrize(
    "pieces",
    [
        [b"data: 1\n\n", b"data: 2\n\n"],
        [b"event: e\ndata: d\n\n"],
        [b"data: a\ndata: b\n\n"],
        [b"data: a\r\n\r\n", b"data: b\r\n\r\n"],
        [b"data: hel", b"lo\n", b"\n"],
        [b"retry: 10\ndata: x\n\n"],
        [b"data: a\n\ndata: unterminated"],
    ],
)
async def test_no_warning_when_both_rules_agree(pieces: list[bytes]) -> None:
    events, caught = await read(pieces)
    whatwg, _ = await read(pieces, rules="whatwg")
    assert events == whatwg
    assert caught == []


async def test_datastar_events_agree() -> None:
    async def handler(c: Context, w: Writer) -> None:
        sse = SSE(w)
        sse.patch_signals({"n": 1})
        sse.patch_signals({"n": 2}, event_id="7")

    app = App()
    app.add(Route("GET /"), handler)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        async with TestClient(app) as client, client.stream("GET", "/") as s:
            events = [e async for e in s.iter_events()]
    # The id makes the key order differ from 6.0's: that warns.
    assert events[1]["id"] == "7"
    assert list(events[1]) == ["event", "id", "data"]
    assert [str(w.message) for w in caught] == [DIFFERS]


async def test_one_warning_per_stream() -> None:
    pieces = [b": ping\n\n", b"event: bare\n\n", b": ping\n\n", b"data: x\n\n"]
    events, caught = await read(pieces)
    assert events == [[], [("event", "bare")], [], [("data", "x")]]
    assert len(caught) == 1


async def test_a_stream_read_in_several_goes_keeps_its_place() -> None:
    app = sse_app({"s": [b": ping\n\ndata: 1\n\ndata: 2\n\n", b"data: 3\n\n"]})

    async def first(s: TestStreamResponse) -> dict[str, str]:
        async for event in s.iter_events():
            return event
        raise AssertionError("the stream ended")

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        async with TestClient(app) as client, client.stream("GET", "/s") as s:
            got = [await first(s) for _ in range(4)]
    assert got == [{}, {"data": "1"}, {"data": "2"}, {"data": "3"}]
    assert [str(w.message) for w in caught if w.category is DeprecationWarning] == [
        DIFFERS
    ]


async def test_rules_cannot_change_within_a_stream() -> None:
    app = sse_app({"s": [b"data: 1\n\n", b"data: 2\n\n"]})
    async with TestClient(app) as client, client.stream("GET", "/s") as s:
        assert await anext(s.iter_events()) == {"data": "1"}
        with pytest.raises(ClientError, match=r"5\.9 rules"):
            await anext(s.iter_events(rules="whatwg"))
    async with TestClient(app) as client, client.stream("GET", "/s") as s:
        assert await anext(s.iter_events(rules="whatwg")) == {"data": "1"}
        with pytest.raises(ClientError, match="whatwg"):
            await anext(s.iter_events())
    async with TestClient(app) as client, client.stream("GET", "/s") as s:
        with pytest.raises(ValueError, match="rules"):
            await anext(s.iter_events(rules="html"))  # type: ignore[arg-type]


async def test_an_event_over_max_event_bytes_warns_and_does_not_raise() -> None:
    big = b"data: " + b"x" * (MiB + 10) + b"\n\n"
    pieces = [big[i : i + 64 * 1024] for i in range(0, len(big), 64 * 1024)]
    events, caught = await read([*pieces, b"data: after\n\n"])
    assert [len(dict(e)["data"]) for e in events] == [MiB + 10, 5]
    assert len(caught) == 1
    message = str(caught[0].message)
    assert "6.0 raises ProtocolError" in message
    assert "max_event_bytes" in message
    assert caught[0].filename == __file__
    with pytest.raises(ProtocolError, match="max_event_bytes"):
        await read(pieces, rules="whatwg")


async def test_max_event_bytes_sets_the_warning_limit() -> None:
    events, caught = await read([b"data: " + b"x" * 100 + b"\n\n"], max_event_bytes=50)
    assert events == [[("data", "x" * 100)]]
    assert "max_event_bytes (50 bytes)" in str(caught[0].message)


async def test_continuation_lines_are_linear() -> None:
    """5.9 joined each continuation line onto a growing str: quadratic."""
    n = 200_000
    body = b"data: x\n" + b" y\n" * n + b"\n"
    start = time.perf_counter()
    events, caught = await read([body])
    assert time.perf_counter() - start < 5
    assert events == [[("data", "x" + "y" * n)]]
    assert [str(w.message) for w in caught] == [DIFFERS]


def test_the_5_9_splitter_is_bounded_and_linear() -> None:
    reader = Events59(limit=1000)
    for _ in range(50):
        reader.feed(b"data: " + b"x" * 5)
        assert reader.next() is None
    reader.feed(b"x" * 1000)
    with pytest.raises(ProtocolError, match="1000 bytes"):
        reader.next()

    reader = Events59()
    reader.feed(b"data: 1\n\n" * 50_000)
    start = time.perf_counter()
    count = 0
    while reader.next() is not None:
        count += 1
    assert count == 50_000
    assert time.perf_counter() - start < 2


@pytest.mark.parametrize(
    ("raw", "event"),
    [
        (b"data: a\ndata: b", {"data": "a\nb"}),
        (b" data : x", {}),
        (b"data", {"data": ""}),
        (b"  event  : e", {}),
        (b"event : e\ndata:x", {"event": "e", "data": "x"}),
        (b"id: 1\r\ndata: 2", {"id": "1", "data": "2"}),
        (b"retry: 5", {}),
        (b"data: \xff", {"data": "�"}),
    ],
)
def test_parse_event_is_the_5_9_parser(raw: bytes, event: dict[str, str]) -> None:
    assert parse_event(raw) == event


# -- other 5.9 behaviour TestClient keeps ------------------------------------------


def status_app() -> App:
    app = App()

    async def status(c: Context, w: Writer) -> None:
        code = int(c.req.query.get("code") or "404")
        size = int(c.req.query.get("size") or "0")
        if size:
            w.text("x" * size, status=code)
        else:
            w.respond(b"", b"text/plain", code)

    async def loop(c: Context, w: Writer) -> None:
        w.headers.set("location", "/loop")
        w.respond(b"", b"text/plain", 302)

    async def echo(c: Context, w: Writer) -> None:
        w.json({"cookie": c.req.headers.get("cookie")})

    app.add(Route("GET /status"), status)
    app.add(Route("GET /loop"), loop)
    app.add(Route("GET /echo"), echo)
    return app


async def test_raise_for_status_keeps_the_5_9_message() -> None:
    async with TestClient(status_app()) as client:
        empty = await client.get("/status?code=404")
        long = await client.get("/status?code=500&size=600")
    with pytest.raises(StatusError) as caught:
        empty.raise_for_status()
    assert str(caught.value) == "404 Not Found: "
    assert isinstance(caught.value, RuntimeError)
    assert caught.value.response is empty
    with pytest.raises(RuntimeError) as caught:
        long.raise_for_status()
    assert str(caught.value) == "500 Internal Server Error: " + "x" * 600


async def test_too_many_redirects_keeps_the_5_9_message() -> None:
    async with TestClient(status_app(), follow_redirects=True) as client:
        with pytest.raises(RuntimeError) as caught:
            await client.get("/loop")
    assert str(caught.value) == "Too many redirects. Exceeded configured limit of 20."


async def test_assigning_client_cookies_replaces_the_jar() -> None:
    async with TestClient(status_app(), cookies={"a": "1"}) as client:
        client.cookies = {"only": "this"}
        assert (await client.get("/echo")).json() == {"cookie": "only=this"}
        client.cookies["more"] = "x y"
        assert (await client.get("/echo")).json() == {"cookie": 'only=this; more="x y"'}


async def test_the_query_is_written_as_in_5_9() -> None:
    async with TestClient(status_app()) as client:
        r = await client.get("/echo?q=a b&flag&z=%2F", params={"k": "v w"})
    assert r.url == "http://testserver/echo?q=a+b&flag=&z=%2F&k=v+w"
    assert r.request.query_string == "q=a+b&flag=&z=%2F&k=v+w"


async def test_test_response_is_the_5_9_dataclass() -> None:
    """`==`, `repr`, `fields`, `replace`, `asdict` and the 5.9 constructor."""

    async def handler(c: Context, w: Writer) -> None:
        w.headers.add("set-cookie", "a=1")
        w.text("hi")

    app = App()
    app.add(Route("GET /"), handler)
    async with TestClient(app) as client:
        first = await client.get("/")
        second = await client.get("/")
    assert [f.name for f in dataclasses.fields(first)] == [
        "status_code",
        "url",
        "headers",
        "content",
        "request",
        "span_id",
        "history",
        "cookies",
    ]
    assert dataclasses.is_dataclass(first)
    assert first == first
    assert first != second  # another span id, as in 5.9
    # Headers and ClientRequest.headers compare by identity, as in 5.9.
    same = dataclasses.replace(
        second, span_id=first.span_id, headers=first.headers, request=first.request
    )
    assert same == first
    assert repr(first).startswith(
        "TestResponse(status_code=200, url='http://testserver/'"
    )
    assert first.cookies == {"a": "1"}
    missing = dataclasses.replace(first, status_code=404, content=b"gone", cookies={})
    assert missing.text == "gone"
    assert not missing.ok
    assert missing.cookies == {}
    with pytest.raises(StatusError, match="404 Not Found: gone"):
        missing.raise_for_status()
    assert dataclasses.asdict(first)["content"] == b"hi"
    made = TestResponse(
        status_code=201,
        url="http://testserver/x",
        headers=first.headers,
        content=b'{"a": 1}',
        request=first.request,
        span_id=first.span_id,
    )
    assert made.json() == {"a": 1}
    assert made.history == []
    assert made.cookies == {}
    assert made.http_version == "HTTP/1.1"
    with pytest.raises(TypeError):
        hash(made)
