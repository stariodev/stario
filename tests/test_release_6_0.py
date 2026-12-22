"""Regression tests for Stario 6.0 security, concurrency, and API fixes."""

from __future__ import annotations

import asyncio
import json
from typing import Literal, TypedDict

import pytest

from stario.datastar import data
from stario.datastar.format import signal_attr_key
from stario.exceptions import StarioError
from stario.http.client._dial import H1_ONLY, Destination
from stario.http.client._pool import LoopState
from stario.http.headers import Headers
from stario.relay import Relay
from stario.telemetry.formatters import dumps_json
from stario.telemetry.noop import NoOpTracer
from stario.telemetry.spans import RecordingSpan
from stario.telemetry.tty import _cell_width, _sanitize


def test_signal_attr_key_rejects_injection_and_double_underscore() -> None:
    with pytest.raises(StarioError):
        signal_attr_key("a__b")
    with pytest.raises(StarioError):
        signal_attr_key("x onfocus=alert(1)")
    assert signal_attr_key("myCount") == "my-count"


def test_datastar_modifier_rejects_double_underscore() -> None:
    with pytest.raises(StarioError):
        data.on_intersect("go()", threshold="0.5__evil")


def test_headers_copy_and_merge() -> None:
    h1 = Headers()
    h1.add("x-a", "1")
    h1.add("x-a", "2")
    h1.set("x-b", "3")

    h2 = h1.copy()
    assert h2.getlist("x-a") == ["1", "2"]
    assert h2.get("x-b") == "3"
    h2.set("x-b", "changed")
    assert h1.get("x-b") == "3"

    h3 = Headers()
    h3.set("x-c", "4")
    h3.merge(h1)
    assert h3.getlist("x-a") == ["1", "2"]
    assert h3.get("x-b") == "3"
    assert h3.get("x-c") == "4"


def test_recording_span_exit_always_ends_even_if_str_fails() -> None:
    class _BadExc(Exception):
        def __str__(self) -> str:
            raise RuntimeError("str failed")

    tracer = NoOpTracer()
    span = RecordingSpan.create(tracer, "work")
    with pytest.raises(_BadExc), span:
        raise _BadExc()
    assert span.finished
    assert span.failed


def test_dumps_json_handles_cycles_and_non_str_keys() -> None:
    cyclic: dict[object, object] = {1: "one"}
    cyclic["self"] = cyclic
    parsed = json.loads(dumps_json(cyclic))
    assert parsed["1"] == "one"
    assert parsed["self"] == "<circular>"


async def test_loop_state_close_clears_destinations_and_kinds() -> None:
    loop = asyncio.get_running_loop()
    state = LoopState(
        loop,
        limit=None,
        idle_connection_timeout=30.0,
        max_header_bytes=8192,
        forget=lambda _loop: None,
    )
    key = ("http", "example.com", 80)
    state.destinations[key] = Destination(
        "http", "example.com", 80, None, None, H1_ONLY
    )
    state.kinds[key] = "h1"
    state.close()
    assert state.destinations == {}
    assert state.kinds == {}


async def test_relay_subscription_resets_dropped_on_reentry() -> None:
    relay: Relay[int] = Relay()
    sub = relay.subscribe("room.*", maxsize=1)
    async with sub:
        relay.publish("room.1", 1)
        relay.publish("room.1", 2)
        assert sub.dropped == 1
    async with sub:
        assert sub.dropped == 0


def test_tty_sanitize_and_cell_width_handle_line_seps_and_format_chars() -> None:
    assert _sanitize("a\u2028b\u2029c", multiline=False) == "a\\u2028b\\u2029c"
    assert _cell_width("\u200b") == 0  # ZERO WIDTH SPACE (Cf)


def test_accept_encoding_nan_and_inf_treated_as_zero() -> None:
    from stario.http.compression import (
        negotiate_content_encoding,
        parse_accept_encoding,
    )

    parsed = parse_accept_encoding(b"gzip;q=nan, br;q=inf, zstd;q=-inf")
    assert parsed[b"gzip"] == 0.0
    assert parsed[b"br"] == 0.0
    assert parsed[b"zstd"] == 0.0
    assert negotiate_content_encoding(b"gzip;q=nan, br;q=inf", (b"gzip", b"br")) is None


def test_styles_rejects_empty_property_name() -> None:
    from stario.markup import styles

    with pytest.raises(StarioError):
        styles({"": "red"})


def test_baked_textarea_preserves_dynamic_leading_newline() -> None:
    from stario import baked, h, render

    @baked
    def editor(text: str):
        return h.Textarea(text)

    @baked
    def code_block(text: str):
        return h.Pre(text)

    assert render(editor("\nhello")) == "<textarea>\n\nhello</textarea>"
    assert render(editor("hello")) == "<textarea>hello</textarea>"
    assert render(code_block("\nline")) == "<pre>\n\nline</pre>"


async def test_multipart_empty_file_parts_count_toward_max_fields() -> None:
    from stario import App, Route
    from stario.exceptions import RequestBodyError
    from stario.forms import read_form
    from stario.testing import TestClient

    app = App()

    async def submit(c, w):
        try:
            with await read_form(c.req, max_fields=2) as form:
                w.text(f"ok:{form.get('a', '')}:{1 if form.file('f') else 0}")
        except RequestBodyError as exc:
            w.text(exc.message, exc.status_code)

    app.add(Route("POST /submit"), submit)

    boundary = "----stario60"
    # 2 empty file parts + 1 text field = 3 > max_fields=2 -> 413
    body_over = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="f1"; filename=""\r\n\r\n'
        f"\r\n--{boundary}\r\n"
        'Content-Disposition: form-data; name="f2"; filename=""\r\n\r\n'
        f"\r\n--{boundary}\r\n"
        'Content-Disposition: form-data; name="a"\r\n\r\nhi'
        f"\r\n--{boundary}--\r\n"
    ).encode()
    # 1 empty-filename part with actual bytes (becomes file, not empty_part) + 2 text fields = ok
    body_file = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="f"; filename=""\r\n\r\nDATA'
        f"\r\n--{boundary}\r\n"
        'Content-Disposition: form-data; name="a"\r\n\r\nhi'
        f"\r\n--{boundary}\r\n"
        'Content-Disposition: form-data; name="b"\r\n\r\n2'
        f"\r\n--{boundary}--\r\n"
    ).encode()

    async with TestClient(app) as client:
        r1 = await client.post(
            "/submit",
            content=body_over,
            headers={"content-type": f"multipart/form-data; boundary={boundary}"},
        )
        assert r1.status_code == 413

        r2 = await client.post(
            "/submit",
            content=body_file,
            headers={"content-type": f"multipart/form-data; boundary={boundary}"},
        )
        assert r2.status_code == 200
        assert r2.text == "ok:hi:1"


async def test_same_origin_checks_scheme_matching_default_ports() -> None:
    from stario import App, Route
    from stario.http.middleware import same_origin
    from stario.testing import TestClient

    app = App()
    app.use(same_origin())

    async def post_ok(c, w):
        w.text("ok")

    app.add(Route("POST /act"), post_ok)

    async with TestClient(app) as client:
        # http://example.com:443 must NOT match Host: example.com
        r1 = await client.post(
            "/act",
            headers={"host": "example.com", "origin": "http://example.com:443"},
        )
        assert r1.status_code == 403

        # https://example.com:80 must NOT match Host: example.com
        r2 = await client.post(
            "/act",
            headers={"host": "example.com", "origin": "https://example.com:80"},
        )
        assert r2.status_code == 403

        # http://example.com:443 DOES match Host: example.com:443
        r3 = await client.post(
            "/act",
            headers={"host": "example.com:443", "origin": "http://example.com:443"},
        )
        assert r3.status_code == 200

        # Empty origin is blocked
        r4 = await client.post(
            "/act",
            headers={"host": "example.com", "origin": ""},
        )
        assert r4.status_code == 403


def test_datastar_cache_full_still_hits_existing_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from stario.datastar import actions, at, attributes

    full = {("get", "/cached"): "@get('/cached')"}
    for i in range(actions.FRAGMENT_CACHE_MAX - 1):
        full[("get", f"/k{i}")] = f"@get('/k{i}')"
    monkeypatch.setattr(actions, "_FETCH", full)
    assert at.get("/cached") is full[("get", "/cached")]

    full_attr = {("data-", "title", "$x"): data.attr("title", "$x")}
    for i in range(actions.FRAGMENT_CACHE_MAX - 1):
        full_attr[("data-", f"k{i}", "$x")] = full_attr[("data-", "title", "$x")]
    monkeypatch.setattr(attributes, "_ATTR", full_attr)
    assert data.attr("title", "$x") is full_attr[("data-", "title", "$x")]


def test_bounded_decoders_grow_on_demand_and_handle_small_chunks() -> None:
    from stario_cython.codecs import (
        BrotliDecoder,
        ZstdDecoder,
        brotli_compress,
        zstd_compress,
    )

    payload = b"hello stario 6.0! " * 200
    for compress, dec_cls in (
        (brotli_compress, BrotliDecoder),
        (zstd_compress, ZstdDecoder),
    ):
        compressed = compress(payload, 3, 0)
        # Huge max_length on small payload must return full payload without error
        dec_big = dec_cls()
        assert dec_big.decompress(compressed, max_length=16 * 1024 * 1024) == payload
        assert dec_big.is_finished()

        # Small max_length looping must reconstruct exact payload
        dec_small = dec_cls()
        out = bytearray()
        tail = compressed
        while not dec_small.is_finished():
            chunk = dec_small.decompress(tail, max_length=128)
            assert len(chunk) <= 128
            out.extend(chunk)
            tail = dec_small.unconsumed_tail
        assert bytes(out) == payload


def test_cookie_and_intersect_reject_bool_and_headers_contains_non_str() -> None:
    from stario.cookies import set_cookie
    from stario_cython.exchange import RequestHeaders

    with pytest.raises(StarioError):
        data.on_intersect("go()", threshold=True)

    class _DummyWriter:
        headers = Headers()

    with pytest.raises(StarioError):
        set_cookie(_DummyWriter(), "sid", "1", expires=True)  # type: ignore[arg-type]

    rh = RequestHeaders({"x-test": "1"})
    assert (123 in rh) is False  # type: ignore[operator]
    assert "x-test" in rh


async def test_loop_state_close_is_idempotent() -> None:
    loop = asyncio.get_running_loop()
    state = LoopState(
        loop,
        limit=None,
        idle_connection_timeout=30.0,
        max_header_bytes=8192,
        forget=lambda _loop: None,
    )
    state.close()
    state.close()
    assert state.closed is True


# =============================================================================
# Pass 3: Explicit 6.0 APIs, security, resilience, and free-threading fixes
# =============================================================================


async def test_group_and_routes_and_global_use_errors() -> None:
    from stario import App, Route
    from stario.testing import TestClient

    calls: list[str] = []

    def tag(name: str):
        def mw(handler):
            async def wrapped(c, w):
                calls.append(name)
                await handler(c, w)

            return wrapped

        return mw

    async def ok(_c, w) -> None:
        w.text("ok")

    app = App()
    with pytest.raises(StarioError, match="global middleware only"):
        app.use("/api", tag("bad"))  # type: ignore[arg-type]

    assert app.use(tag("global")) is app

    with app.group(tag("auth")):
        with pytest.raises(StarioError, match="cannot be called inside"):
            app.use(tag("nope"))
        with pytest.raises(StarioError, match="Cannot freeze router"):
            app.freeze()
        app.add(Route("GET /private"), ok)
        with app.group(tag("admin")):
            app.add(Route("GET /admin"), ok)

    app.add(Route("GET /public"), ok)

    entries = app.routes()
    assert [e.route.path for e in entries] == ["/private", "/admin", "/public"]
    assert len(entries[0].middleware) == 1
    assert len(entries[1].middleware) == 2
    assert len(entries[2].middleware) == 0

    async with TestClient(app) as client:
        assert (await client.get("/public")).status_code == 200
        assert calls == ["global"]
        calls.clear()
        assert (await client.get("/admin")).status_code == 200
        assert calls == ["global", "auth", "admin"]


async def test_state_key_typed_and_identity_isolated() -> None:
    from stario import App, Route, StateKey
    from stario.exceptions import StarioRuntime
    from stario.testing import TestClient

    user_a: StateKey[str] = StateKey("user")
    user_b: StateKey[int] = StateKey("user")

    async def handler(c, w) -> None:
        assert c.get(user_a) is None
        assert c.get(user_a, "anon") == "anon"
        with pytest.raises(StarioRuntime):
            c.require(user_a)
        c.set(user_a, "alice")
        c.set(user_b, 42)
        assert c.require(user_a) == "alice"
        assert c.require(user_b) == 42
        c.delete(user_a)
        c.delete(user_a)  # idempotent
        assert c.get(user_a) is None
        assert c.require(user_b) == 42
        w.text("ok")

    app = App()
    app.add(Route("GET /state"), handler)
    async with TestClient(app) as client:
        resp = await client.get("/state")
        assert resp.status_code == 200
        assert resp.text == "ok"


class _ItemSchema(TypedDict):
    name: str
    role: Literal["admin", "member"]
    score: float


async def test_read_json_schema_literal_and_strict_rfc8259() -> None:
    from stario import App, Route, read_json
    from stario.datastar import read_signals
    from stario.json import loads
    from stario.testing import TestClient

    for bad in ("NaN", "Infinity", "-Infinity"):
        with pytest.raises(ValueError, match="Invalid JSON constant"):
            loads(bad)

    async def create(c, w) -> None:
        item = await read_json(c.req, _ItemSchema)
        w.json({"got": item["name"], "role": item["role"], "score": item["score"]})

    async def sig(c, w) -> None:
        data_sig = await read_signals(c.req, _ItemSchema)
        w.json({"role": data_sig["role"]})

    app = App()
    app.add(Route("POST /items"), create)
    app.add(Route("POST /sig"), sig)

    async with TestClient(app) as client:
        # 415 on non-JSON content-type
        r415 = await client.post(
            "/items", content=b'{"name":"a"}', headers={"content-type": "text/plain"}
        )
        assert r415.status_code == 415
        # 400 on empty body
        assert (await client.post("/items", content=b"")).status_code == 400
        # 400 on NaN
        assert (
            await client.post(
                "/items",
                content=b'{"name":"a","role":"admin","score":NaN}',
                headers={"content-type": "application/json"},
            )
        ).status_code == 400
        # 400 on bad Literal value
        assert (
            await client.post(
                "/items", json={"name": "a", "role": "guest", "score": 1.0}
            )
        ).status_code == 400
        # 200 on valid payload
        ok = await client.post(
            "/items", json={"name": "a", "role": "admin", "score": 2}
        )
        assert ok.status_code == 200
        assert ok.json() == {"got": "a", "role": "admin", "score": 2}
        # Literal also works in read_signals
        assert (
            await client.post("/sig", json={"name": "a", "role": "guest", "score": 1.0})
        ).status_code == 400
        ok_sig = await client.post(
            "/sig", json={"name": "a", "role": "member", "score": 1.0}
        )
        assert ok_sig.status_code == 200
        assert ok_sig.json() == {"role": "member"}


async def test_redirect_default_status_is_303_and_req_peer() -> None:
    from stario import App, Route
    from stario.testing import TestClient
    from tests.cython.http import read_response, running_server

    app = App()

    async def redir(_c, w) -> None:
        w.redirect("/next")

    async def who(c, w) -> None:
        w.text(c.req.peer)

    app.add(Route("POST /go"), redir)
    app.add(Route("GET /peer"), who)

    async with TestClient(app, follow_redirects=False) as client:
        r = await client.post("/go")
        assert r.status_code == 303
        assert r.headers.get("location") == "/next"
        # In-memory transport has no socket peer -> ""
        p = await client.get("/peer", headers={"x-forwarded-for": "1.2.3.4"})
        assert p.text == ""

    async with running_server(app) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            b"GET /peer HTTP/1.1\r\nHost: t\r\nX-Forwarded-For: 1.2.3.4\r\n\r\n"
        )
        await writer.drain()
        raw = await read_response(reader)
        writer.close()
        assert raw.endswith(b"127.0.0.1")


def test_attrs_immutability_and_json_tracer_resilience() -> None:
    import io
    import json

    from stario.markup import Attrs
    from stario.telemetry.json import JsonTracer

    with pytest.raises(TypeError):
        Attrs.__new__(Attrs)  # type: ignore[call-arg]

    for bad_interval in (float("nan"), float("inf"), -1.0, 0.0):
        with pytest.raises(ValueError, match="flush_interval"):
            JsonTracer(io.StringIO(), flush_interval=bad_interval)

    buf = io.StringIO()
    with JsonTracer(buf) as tracer:
        s1 = tracer.create("ok.span")
        s1.start()
        s1.end()
        s2 = tracer.create("bad.surrogate", {"val": "\ud800"})
        s2.start()
        s2.end()
        s3 = tracer.create("ok.span.after")
        s3.start()
        s3.end()

    lines = [json.loads(line) for line in buf.getvalue().splitlines()]
    names = [entry["name"] for entry in lines]
    assert "ok.span" in names
    assert "ok.span.after" in names


async def test_same_origin_rejects_userinfo_at_and_cookie_bool_max_age() -> None:
    from stario import App, Route
    from stario.cookies import SignedCookie, set_cookie
    from stario.http.middleware import same_origin
    from stario.testing import TestClient

    app = App()
    app.use(same_origin())

    async def ok(_c, w) -> None:
        w.text("ok")

    app.add(Route("POST /act"), ok)

    async with TestClient(app) as client:
        r = await client.post(
            "/act",
            headers={"host": "example.com", "origin": "https://evil.com@example.com"},
        )
        assert r.status_code == 403

    class _DummyWriter:
        headers = Headers()

    with pytest.raises(StarioError, match="max_age"):
        set_cookie(_DummyWriter(), "sid", "1", max_age=True)  # type: ignore[arg-type]

    with pytest.raises(StarioError, match="SameSite=None"):
        SignedCookie("sid", keys=[b"k" * 32], samesite="none", secure=False)

    with pytest.raises(StarioError):
        SignedCookie("sid", keys=[b"k" * 32], max_age=True)  # type: ignore[arg-type]


async def test_relay_cancel_deliver_race_preserves_message() -> None:
    from stario import Relay

    relay: Relay[str] = Relay()
    async with relay.subscribe("a") as sub:
        task = asyncio.create_task(sub.receive())
        await asyncio.sleep(0)
        # Deliver directly into the waiter, then cancel the task before it resumes.
        relay.publish("a", "first")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # The delivered message must be back at the front of the inbox.
        msg = await sub.receive()
        assert msg == ("a", "first")
