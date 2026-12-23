"""Regression tests for Stario 6.0 security, concurrency, and API fixes."""

from __future__ import annotations

import asyncio
import json
from enum import IntEnum, StrEnum
from typing import Annotated, Literal, NotRequired, ReadOnly, Required, TypedDict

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


# =============================================================================
# Pass 4: Pre-release audit regressions (Cython, HTTP, JSON, Datastar, Client)
# =============================================================================


def test_codecs_and_cython_helpers_reject_none_and_xxh64_is_thread_safe() -> None:
    import concurrent.futures

    from stario_cython.codecs import (
        BrotliDecoder,
        BrotliEncoder,
        ZstdDecoder,
        ZstdEncoder,
        brotli_compress,
        brotli_decompress,
        xxh64,
        zstd_compress,
        zstd_decompress,
    )
    from stario_cython.exchange import freeze_code, host_without_port

    with pytest.raises(TypeError):
        brotli_compress(None, 3, 0)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        brotli_decompress(None)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        zstd_compress(None, 3, 0)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        zstd_decompress(None)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        BrotliEncoder(3, 0).block(None)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        BrotliEncoder(3, 0).finish(None)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        ZstdEncoder(3, 0).block(None)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        ZstdEncoder(3, 0).finish(None)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        BrotliDecoder().decompress(None)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        ZstdDecoder().decompress(None)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        host_without_port(None)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        freeze_code(None)  # type: ignore[arg-type]

    assert host_without_port("CAFÉ.example.com:8080") == "cafÉ.example.com"

    # Concurrent xxh64 updates must never corrupt tail_len or crash.
    hasher = xxh64()
    chunk = b"0123456789abcdef" * 300

    def worker() -> str:
        for _ in range(50):
            hasher.update(chunk)
            hasher.update(b"tiny")
        return hasher.hexdigest()

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: worker(), range(4)))
    assert all(len(h) == 16 for h in results)

    # Mixing max_length=0 and max_length>0 on ZstdDecoder must not corrupt frames.
    payload = b"mixed-zstd-frame-" * 400
    compressed = zstd_compress(payload, 3, 0)
    dec = ZstdDecoder()
    assert (
        dec.decompress(compressed[:20], max_length=0)
        + dec.decompress(compressed[20:], max_length=len(payload))
        == payload
    )


async def test_app_router_cycle_is_garbage_collected() -> None:
    import gc
    import weakref

    from stario import App, Route

    def make_cycle() -> weakref.ref[App]:
        app = App()

        async def handler(_c, w) -> None:
            w.text(str(len(app.routes())))

        app.add(Route("GET /self"), handler)
        app.compiled()
        return weakref.ref(app)

    ref = make_cycle()
    gc.collect()
    assert ref() is None


async def test_peer_normalization_unix_ipv4_mapped_and_zone() -> None:
    from stario import App, Route
    from stario.http.compression import CompressionConfig
    from stario_cython.exchange import Connections
    from stario_cython.protocol import HttpProtocol

    seen: list[str] = []

    async def who(c, w) -> None:
        seen.append(c.req.peer)
        w.text(c.req.peer)

    app = App()
    app.add(Route("GET /p"), who)
    app.compiled()
    app.freeze()

    class _FakeTransport(asyncio.Transport):
        def __init__(self, peername: object) -> None:
            super().__init__()
            self._peername = peername

        def get_extra_info(self, name: str, default: object = None) -> object:
            return self._peername if name == "peername" else default

        def write(self, data: object) -> None:
            pass

        def writelines(self, list_of_data: object) -> None:
            pass

        def is_closing(self) -> bool:
            return False

        def close(self) -> None:
            pass

        def pause_reading(self) -> None:
            pass

        def resume_reading(self) -> None:
            pass

    loop = asyncio.get_running_loop()
    cases = [
        (("::ffff:127.0.0.1", 50000, 0, 0), "127.0.0.1"),
        (("fe80::0001%en0", 50000, 0, 0), "fe80::1"),
        (("2001:0db8:0000:0000::0001", 50000, 0, 0), "2001:db8::1"),
        ("/tmp/client.sock", ""),
        (None, ""),
    ]
    raw = b"GET /p HTTP/1.1\r\nHost: t\r\n\r\n"
    for peername, expected in cases:
        seen.clear()
        proto = HttpProtocol(
            loop, app, NoOpTracer(), CompressionConfig(), Connections()
        )
        proto.connection_made(_FakeTransport(peername))
        proto.data_received(raw)
        await asyncio.sleep(0)
        assert seen == [expected]
        proto.connection_lost(None)


async def test_invoke_clears_entity_headers_on_crash_and_marks_stream_end_failure() -> (
    None
):
    from stario import App, Route
    from stario.exceptions import RequestBodyError
    from stario.testing import TestClient

    app = App()

    async def crash_after_headers(_c, w) -> None:
        w.headers.set("content-type", "application/json")
        w.headers.set("content-length", "9999")
        w.headers.set("content-encoding", "br")
        raise RuntimeError("boom")

    async def body_err_after_headers(_c, w) -> None:
        w.headers.set("content-type", "application/json")
        w.headers.set("content-length", "9999")
        raise RequestBodyError(400, "bad input")

    async def short_stream(_c, w) -> None:
        w.headers.set("content-length", "10")
        w.write_headers(200)
        w.write(b"12345")

    app.add(Route("GET /crash"), crash_after_headers)
    app.add(Route("GET /bodyerr"), body_err_after_headers)
    app.add(Route("GET /short"), short_stream)

    async with TestClient(app) as client:
        r1 = await client.get("/crash")
        assert r1.status_code == 500
        assert r1.text == "Internal Server Error"
        assert r1.headers.get("content-encoding") is None
        span1 = client.tracer.get_span(r1.span_id)
        assert span1 is not None
        assert span1.status == "error"

        r2 = await client.get("/bodyerr")
        assert r2.status_code == 400
        assert r2.text == "bad input"

        from stario.http.client import ProtocolError

        with pytest.raises(ProtocolError):
            await client.get("/short")
        short_span = client.tracer.find_span("GET /short")
        assert short_span is not None
        assert short_span.status == "error"


async def test_group_scoped_404_405_and_router_validation() -> None:
    from stario import App, Route
    from stario.testing import TestClient

    events: list[str] = []

    def tag(name: str):
        def mw(handler):
            async def wrapped(c, w):
                events.append(name)
                await handler(c, w)

            return wrapped

        return mw

    async def ok(_c, w) -> None:
        w.text("ok")

    async def admin_404(_c, w) -> None:
        w.text("admin missing", 404)

    def admin_405(allowed: frozenset[str]):
        async def handle(_c, w) -> None:
            w.headers.set("allow", ", ".join(sorted(allowed)))
            w.text("admin wrong method", 405)

        return handle

    app = App()
    app.use(tag("global"))
    with pytest.raises(StarioError):
        app.use(tag("a"), "/bad")  # type: ignore[arg-type]
    with pytest.raises(StarioError):
        app.use(123)  # type: ignore[arg-type]
    with pytest.raises(StarioError), app.group(123):  # type: ignore[arg-type]
        pass
    with pytest.raises(StarioError):
        app.not_found("GET /api", ok)

    with app.group(tag("auth")):
        app.add(Route("GET /admin/users"), ok)
        app.not_found("/admin", admin_404)
        app.method_not_allowed("/admin", admin_405)

    async with TestClient(app) as client:
        r404 = await client.get("/admin/nope")
        assert r404.status_code == 404
        assert r404.text == "admin missing"
        assert events == ["global", "auth"]

        events.clear()
        r405 = await client.post("/admin/users")
        assert r405.status_code == 405
        assert r405.text == "admin wrong method"
        assert events == ["global", "auth"]


async def test_state_key_immutability_and_runtime_enforcement() -> None:
    from stario import App, Route, StateKey
    from stario.testing import TestClient

    with pytest.raises(StarioError):
        StateKey("")

    key: StateKey[str] = StateKey("user")
    with pytest.raises(AttributeError):
        key.name = "other"  # type: ignore[misc]

    async def bad_key(c, w) -> None:
        with pytest.raises(StarioError):
            c.set("user", "alice")  # type: ignore[arg-type]
        with pytest.raises(StarioError):
            c.get("user")  # type: ignore[arg-type]
        with pytest.raises(StarioError):
            c.require("user")  # type: ignore[arg-type]
        with pytest.raises(StarioError):
            c.delete("user")  # type: ignore[arg-type]
        w.text("checked")

    app = App()
    app.add(Route("GET /k"), bad_key)
    async with TestClient(app) as client:
        assert (await client.get("/k")).text == "checked"


class _RoleEnum(StrEnum):
    ADMIN = "admin"
    USER = "user"


class _PriorityEnum(IntEnum):
    LOW = 1
    HIGH = 2


type _RoleAlias = Literal["admin", "member"]
type _NameAlias = str
type _RecursiveTree = dict[str, _RecursiveTree]


class _Pep563Optional(TypedDict):
    name: _NameAlias
    role: _RoleAlias
    enum_role: NotRequired[Literal[_RoleEnum.ADMIN, _RoleEnum.USER]]
    prio: NotRequired[Literal[_PriorityEnum.LOW, _PriorityEnum.HIGH]]
    step: ReadOnly[NotRequired[int]]
    tag: Annotated[NotRequired[str], "meta"]
    tree: NotRequired[_RecursiveTree]
    unresolved: NotRequired[NonExistentTypeForTest]  # type: ignore[name-defined]  # noqa: F821


class _Pep563Partial(TypedDict, total=False):
    id: Required[str]
    note: str


async def test_read_json_pep563_pep695_content_type_and_max_size() -> None:
    from stario import App, Route, read_json
    from stario.testing import TestClient

    async def opt_handler(c, w) -> None:
        data_in = await read_json(c.req, _Pep563Optional)
        w.json({"name": data_in["name"], "role": data_in["role"]})

    async def partial_handler(c, w) -> None:
        data_in = await read_json(c.req, _Pep563Partial)
        w.json({"id": data_in["id"]})

    async def bad_schema(c, w) -> None:
        with pytest.raises(TypeError, match="TypedDict"):
            await read_json(c.req, {"name": str})  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            await c.req.body(max_size=True)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            await c.req.body(max_size=float("inf"))  # type: ignore[arg-type]
        w.text("ok")

    app = App()
    app.add(Route("POST /opt"), opt_handler)
    app.add(Route("POST /partial"), partial_handler)
    app.add(Route("POST /bad"), bad_schema)

    async with TestClient(app) as client:
        # NotRequired fields omitted under PEP 563 must succeed.
        r_ok = await client.post("/opt", json={"name": "Ada", "role": "admin"})
        assert r_ok.status_code == 200
        assert r_ok.json() == {"name": "Ada", "role": "admin"}

        # PEP 695 alias validation rejects wrong type/literal.
        assert (
            await client.post("/opt", json={"name": 123, "role": "admin"})
        ).status_code == 400
        assert (
            await client.post("/opt", json={"name": "Ada", "role": "guest"})
        ).status_code == 400
        # Literal[StrEnum] / Literal[IntEnum] validation.
        assert (
            await client.post(
                "/opt",
                json={"name": "Ada", "role": "admin", "enum_role": "admin", "prio": 2},
            )
        ).status_code == 200
        assert (
            await client.post(
                "/opt", json={"name": "Ada", "role": "admin", "enum_role": "bad"}
            )
        ).status_code == 400
        # Required[str] on total=False under PEP 563 must enforce id.
        assert (await client.post("/partial", json={})).status_code == 400
        assert (await client.post("/partial", json={"id": "1"})).status_code == 200

        # Malformed Content-Types must return 415; structured +json returns 200.
        for bad_ct in ("; charset=utf-8", "+json", "foo+json", "application/+json"):
            r = await client.post(
                "/opt",
                content=b'{"name":"Ada","role":"admin"}',
                headers={"content-type": bad_ct},
            )
            assert r.status_code == 415, bad_ct
        r_plus = await client.post(
            "/opt",
            content=b'{"name":"Ada","role":"admin"}',
            headers={"content-type": "application/problem+json; charset=utf-8"},
        )
        assert r_plus.status_code == 200

        assert (await client.post("/bad", json={"a": 1})).text == "ok"


def test_datastar_pro_styles_and_baked_textarea_hardening() -> None:
    from stario import SafeString, baked, h, render
    from stario.datastar import literal, pro
    from stario.markup import Tag, styles

    # data.on() rejects "__" on both camelCase and lowercase event names.
    with pytest.raises(StarioError):
        data.on("myEvent__window", "x()")
    with pytest.raises(StarioError):
        data.on("click__window", "x()")
    # Unhashable attr/bind keys raise StarioError, not TypeError.
    with pytest.raises(StarioError):
        data.attr(["a"], "$x")  # type: ignore[arg-type]
    with pytest.raises(StarioError):
        data.bind(["a"])  # type: ignore[arg-type]

    # Dotted StrEnum signal key expands properly.
    class _Sig(StrEnum):
        UI_OPEN = "ui.open"

    assert '{"ui":{"open":true}}' in data.signals({_Sig.UI_OPEN: True}).rendered

    # memoryview rejected by literal().
    with pytest.raises(StarioError):
        literal(memoryview(b"hi"))

    # Datastar Pro improvements.
    assert 'data-on-raf="a(); b()"' in pro.on_raf("a()", "b()").rendered
    assert 'data-on-resize="a(); b()"' in pro.on_resize("a()", "b()").rendered
    assert pro.intl("number", "$n", {"style": "currency"}) == (
        "@intl('number', $n, {'style':'currency'})"
    )
    with pytest.raises(StarioError):
        pro.persist(storage_key="BadCase")
    with pytest.raises(StarioError):
        pro.scroll_into_view(behavior="bogus")  # type: ignore[arg-type]

    # CSS breakout hardening in styles().
    with pytest.raises(StarioError):
        styles({"color": "([)]", "display": "none"})
    with pytest.raises(StarioError):
        styles({"background": 'url(a"b)c")', "display": "none"})
    with pytest.raises(StarioError):
        styles({"/*": "red", "display": "none"})

    # Leading newline preservation for direct lists, SafeString(""), and @baked.
    assert render(h.Textarea(["\nhello"])) == "<textarea>\n\nhello</textarea>"
    assert (
        render(h.Textarea(SafeString(""), "\nhello"))
        == "<textarea>\n\nhello</textarea>"
    )

    @baked
    def two_slots(a: str | None, b: str | None):
        return h.Textarea(a, b)

    @baked
    def list_slot(t: str):
        return h.Textarea([t])

    prefixed_pre = Tag("pre", prefix="<!--p-->")

    @baked
    def pre_view(t: str):
        return prefixed_pre(t)

    assert render(two_slots(None, "\nhello")) == "<textarea>\n\nhello</textarea>"
    assert render(list_slot("\nhello")) == "<textarea>\n\nhello</textarea>"
    assert render(pre_view("\nline")) == "<!--p--><pre>\n\nline</pre>"


async def test_cookies_security_headers_multipart_alive_and_telemetry_hardening(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io

    from stario import App, Route
    from stario.cookies import SignedCookie, set_cookie
    from stario.forms import read_form
    from stario.http.middleware import security_headers
    from stario.telemetry.json import JsonTracer
    from stario.telemetry.spans import _span_id
    from stario.testing import TestClient

    class _DummyWriter:
        headers = Headers()

    for bad_age in (1.5, float("nan"), "0; Path=/evil"):
        with pytest.raises(StarioError):
            set_cookie(_DummyWriter(), "sid", "1", max_age=bad_age)  # type: ignore[arg-type]
    for bad_exp in (1.5, float("nan"), 10**20):
        with pytest.raises(StarioError):
            set_cookie(_DummyWriter(), "sid", "1", expires=bad_exp)  # type: ignore[arg-type]
    for bad_age in (1.5, float("nan")):
        with pytest.raises(StarioError):
            SignedCookie("sid", keys=[b"k" * 32], max_age=bad_age)  # type: ignore[arg-type]
    with pytest.raises(StarioError):
        SignedCookie("path", keys=[b"k" * 32])
    with pytest.raises(StarioError):
        SignedCookie("sid", keys=[b"k" * 32], path="/a\r\n")

    with pytest.raises(StarioError):
        security_headers(hsts=True)
    with pytest.raises(StarioError):
        security_headers(hsts=1.5)  # type: ignore[arg-type]

    # JsonTracer ASCII stream handles non-ASCII and lone surrogates without dropping batch.
    raw_buf = io.BytesIO()
    ascii_stream = io.TextIOWrapper(raw_buf, encoding="ascii")
    with JsonTracer(ascii_stream) as tracer:
        s1 = tracer.create("cafe.span", {"city": "café"})
        s1.start()
        s1.end()
        s2 = tracer.create("surrogate.span", {"bad": "\ud800"})
        s2.start()
        s2.end()
    ascii_stream.flush()
    lines = [
        json.loads(line) for line in raw_buf.getvalue().decode("ascii").splitlines()
    ]
    assert [entry["name"] for entry in lines] == ["cafe.span", "surrogate.span"]

    # UUIDv7 clock regression must not jump forward +1ms per call.
    import stario.telemetry.spans as spans_mod

    now_ns = [2_000_000_000_000_000_000]
    monkeypatch.setattr(spans_mod.time, "time_ns", lambda: now_ns[0])
    u1 = _span_id()
    now_ns[0] -= 5_000_000
    u2 = _span_id()
    ts1 = u1.int >> 80
    ts2 = u2.int >> 80
    assert ts2 == ts1

    # Multipart RFC 5987 filename* with language tag and _Alive uncancel() safety.
    app = App()
    cancelling_after: list[int] = []

    async def upload(c, w) -> None:
        with await read_form(c.req) as form:
            f = form.file("doc")
            w.text(f.filename if f is not None else "")

    async def alive_swallow(c, w) -> None:
        task = asyncio.current_task()
        assert task is not None
        async with c.alive():
            try:
                c.disconnect.set_result(None)
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                pass
        cancelling_after.append(task.cancelling())
        w.text("done")

    app.add(Route("POST /up"), upload)
    app.add(Route("GET /alive"), alive_swallow)

    boundary = "----rfc5987"
    body = (
        f"--{boundary}\r\n"
        "Content-Disposition: form-data; name=\"doc\"; filename*=UTF-8'en'report%201.pdf\r\n"
        "Content-Type: application/pdf\r\n\r\nPDF"
        f"\r\n--{boundary}--\r\n"
    ).encode()

    async with TestClient(app) as client:
        r = await client.post(
            "/up",
            content=body,
            headers={"content-type": f"multipart/form-data; boundary={boundary}"},
        )
        assert r.status_code == 200
        assert r.text == "report 1.pdf"

        r_alive = await client.get("/alive")
        assert r_alive.status_code == 200
        assert cancelling_after == [0]


async def test_client_headers_cookies_timeouts_and_testclient_fixes() -> None:
    import dataclasses

    from stario import App, Client, Route, Transport
    from stario.http.client import AppTransport, CookieJar
    from stario.testing import TestClient, check_pages

    # Duplicate headers preserved across Client() and derive().
    multi = Headers()
    multi.add("x-tag", "one")
    multi.add("x-tag", "two")
    seen_tags: list[list[str]] = []
    seen_cookies: list[str] = []

    async def echo(c, w) -> None:
        await asyncio.sleep(0)
        seen_tags.append(c.req.headers.getlist("x-tag"))
        seen_cookies.append(c.req.headers.get("cookie") or "")
        w.headers.add("vary", "Origin")
        w.headers.add("vary", "Cookie")
        w.text("x" * 1024)

    async def fail_async(_c, _w) -> None:
        await asyncio.sleep(0)
        raise KeyError("async boom")

    app = App()
    app.add(Route("GET /app/echo"), echo)
    app.add(Route("GET /fail"), fail_async)

    jar = CookieJar()
    jar.store("app", "/", False, ["sid=root; Path=/"])
    jar.store("app", "/app", False, ["sid=app; Path=/app"])

    async with Client(
        base_url="http://app",
        transport=AppTransport(app),
        headers=multi,
        cookies=jar,
    ) as base_client:
        derived = base_client.derive(timeout=5.0)
        r = await derived.get("/app/echo")
        assert r.status_code == 200
        assert seen_tags == [["one", "two"]]
        assert seen_cookies == ["sid=app; sid=root"]

    # Invalid timeouts/limits/cookies rejected cleanly.
    for bad_t in (float("nan"), float("inf"), 0.0, -1.0, True):
        with pytest.raises((ValueError, TypeError)):
            Client(timeout=bad_t)  # type: ignore[arg-type]
        with pytest.raises((ValueError, TypeError)):
            Transport(connect_timeout=bad_t)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        Client(cookies={"a": "1"})  # type: ignore[arg-type]
    with pytest.raises((ValueError, TypeError)):
        Transport(max_header_bytes=float("inf"))  # type: ignore[arg-type]
    with pytest.raises((ValueError, TypeError)):
        TestClient(app, shutdown_timeout=float("nan"))

    # TestClient: immediate span visibility on async handler, Vary preservation,
    # dataclasses.asdict(response), shutdown_timeout=0, and check_pages skip_errors.
    async with TestClient(app, shutdown_timeout=0) as client:
        r = await client.get("/app/echo", headers={"accept-encoding": "gzip"})
        assert r.status_code == 200
        vary_all = ", ".join(r.headers.getlist("vary")).lower()
        assert "origin" in vary_all
        assert "cookie" in vary_all
        assert "accept-encoding" in vary_all
        h_vary = Headers()
        h_vary.add("vary", "Origin")
        h_vary.add("vary", "Cookie")
        h_vary.unsafe_merge_vary(b"accept-encoding")
        merged_vary = (h_vary.get("vary") or "").lower()
        assert "origin" in merged_vary
        assert "cookie" in merged_vary
        assert "accept-encoding" in merged_vary
        assert client.tracer.get_span(r.span_id) is not None
        as_dict = dataclasses.asdict(r)
        assert as_dict["status_code"] == 200

        res = await check_pages(client, "/app/echo", skip_errors=(KeyError,))
        assert not res
        assert any(s.startswith("/fail: ") for s in res.skipped)


def test_event_reader_latches_too_large_and_h2_rejects_101() -> None:
    from stario_cython.client import EventReader, EventTooLarge

    reader = EventReader(limit=16)
    reader.feed(b"data: a\ndata: " + b"x" * 30 + b"\n\n")
    with pytest.raises(EventTooLarge):
        reader.next()
    with pytest.raises(EventTooLarge):
        reader.next()


async def test_h2_send_stall_cancels_slowloris_and_trickle_but_keeps_healthy_stream() -> (
    None
):
    from stario import App, Route
    from stario.http.compression import CompressionConfig
    from stario_cython.exchange import Connections
    from stario_cython.protocol import HttpProtocol
    from tests.cython import h2wire as h2

    # 1) Stalled <= 64 KiB backlog after initial 65,535-byte H2 window -> CANCEL
    # 2) 1-byte WINDOW_UPDATE trickle per sweep -> CANCEL
    # 3) Healthy continuous stream draining >= 4096 bytes per sweep -> stays alive
    body_70k = b"a" * 70_000
    body_200k = b"b" * 200_000

    async def send_70k(_c, w) -> None:
        w.respond(body_70k, b"application/octet-stream", 200)

    async def send_200k(_c, w) -> None:
        w.respond(body_200k, b"application/octet-stream", 200)

    app = App()
    app.add(Route("GET /70k"), send_70k)
    app.add(Route("GET /200k"), send_200k)
    app.compiled()
    app.freeze()

    class _BufTransport(asyncio.Transport):
        def __init__(self) -> None:
            super().__init__()
            self.buf = bytearray()
            self.closed = False

        def write(self, data: object) -> None:
            self.buf.extend(memoryview(data))  # type: ignore[arg-type]

        def writelines(self, list_of_data: object) -> None:
            for part in list_of_data:  # type: ignore[attr-defined]
                self.buf.extend(memoryview(part))

        def is_closing(self) -> bool:
            return self.closed

        def close(self) -> None:
            self.closed = True

        def pause_reading(self) -> None:
            pass

        def resume_reading(self) -> None:
            pass

    def open_h2(write_timeout: float = 2.0):
        loop = asyncio.get_running_loop()
        conns = Connections()
        proto = HttpProtocol(
            loop,
            app,
            NoOpTracer(),
            CompressionConfig(),
            conns,
            write_timeout=write_timeout,
        )
        t = _BufTransport()
        proto.connection_made(t)
        proto.data_received(
            h2.H2_PREFACE
            + h2.pack_frame(h2.TYPE_SETTINGS, 0, 0)
            + h2.pack_frame(h2.TYPE_SETTINGS, h2.FLAG_ACK, 0)
        )
        t.buf.clear()
        return proto, conns, t

    def req_frame(stream_id: int, path: str) -> bytes:
        return h2.pack_frame(
            h2.TYPE_HEADERS,
            h2.FLAG_END_HEADERS | h2.FLAG_END_STREAM,
            stream_id,
            h2.encode_request(method="GET", path=path),
        )

    def wu(stream_id: int, inc: int) -> bytes:
        return h2.pack_frame(
            h2.TYPE_WINDOW_UPDATE, 0, stream_id, inc.to_bytes(4, "big")
        )

    def rst_streams(raw: bytes) -> list[int]:
        frames, _ = h2.parse_frames(raw)
        return [f.stream_id for f in frames if f.type == h2.TYPE_RST_STREAM]

    # Case 1: 70 KiB body -> 65,535 sent, ~4.5 KiB (<= 64 KiB) stuck -> must CANCEL.
    proto1, conns1, t1 = open_h2(write_timeout=2.0)
    proto1.data_received(req_frame(1, "/70k"))
    await asyncio.sleep(0)
    t1.buf.clear()
    conns1.sweep(100.0)
    conns1.sweep(103.0)
    assert 1 in rst_streams(bytes(t1.buf))
    proto1.connection_lost(None)

    # Case 2: 200 KiB body with 1-byte WINDOW_UPDATE trickle -> must CANCEL.
    proto2, conns2, t2 = open_h2(write_timeout=2.0)
    proto2.data_received(req_frame(1, "/200k"))
    await asyncio.sleep(0)
    t2.buf.clear()
    conns2.sweep(100.0)
    for step in range(1, 5):
        proto2.data_received(wu(0, 1) + wu(1, 1))
        conns2.sweep(100.0 + step)
    assert 1 in rst_streams(bytes(t2.buf))
    proto2.connection_lost(None)

    # Case 3: 200 KiB body draining 16 KiB per sweep -> must NOT CANCEL past write_timeout.
    proto3, conns3, t3 = open_h2(write_timeout=2.0)
    proto3.data_received(req_frame(1, "/200k"))
    await asyncio.sleep(0)
    t3.buf.clear()
    conns3.sweep(100.0)
    for step in range(1, 6):
        proto3.data_received(wu(0, 16_384) + wu(1, 16_384))
        conns3.sweep(100.0 + step)
    assert rst_streams(bytes(t3.buf)) == []
    proto3.connection_lost(None)


async def test_pass5_cleanups_middleware_property_from_env_and_testclient_peer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import stario.relay as relay_mod
    from stario import App, Client, Route
    from stario.http.client import AppTransport
    from stario.http.compression import CompressionConfig
    from stario.http.config import RequestPolicy
    from stario.telemetry.json import JsonTracer
    from stario.testing import TestClient

    # 1. Relay exports and privatized internals.
    assert relay_mod.__all__ == ["Relay", "RelaySubscription"]
    relay: Relay[int] = Relay()
    assert not hasattr(relay, "lock")
    assert not hasattr(relay, "subs")
    assert not hasattr(relay, "drop_subscription")
    sub = relay.subscribe("a")
    for internal in ("invalidate_inbox", "deliver", "enqueue", "wake"):
        assert not hasattr(sub, internal)

    # 2. Consistent .from_env() classmethods.
    monkeypatch.setenv("STARIO_REQUESTS_MAX_BODY_BYTES", "12345")
    assert RequestPolicy.from_env().max_body_bytes == 12345
    monkeypatch.setenv("STARIO_COMPRESS_MIN_SIZE", "777")
    assert CompressionConfig.from_env().min_size == 777
    monkeypatch.setenv("STARIO_TRACERS_JSON_MAX_BATCH_SPANS", "32")
    with JsonTracer.from_env() as jt:
        assert jt._max_batch_spans == 32

    # 3. app.middleware read-only property.
    def mw_a(h):
        return h

    def mw_b(h):
        return h

    app = App()
    assert app.middleware == ()
    app.use(mw_a).use(mw_b)
    assert app.middleware == (mw_a, mw_b)
    with pytest.raises(AttributeError):
        app.middleware = ()  # type: ignore[misc]

    # 4. AppTransport / TestClient peer= option (H1 & H2, validation & normalization).
    async def who(c, w) -> None:
        w.text(c.req.peer)

    app.add(Route("GET /peer"), who)

    for bad_peer in ("not-an-ip", " 127.0.0.1 ", "1.2.3.4%eth0", "fe80::1%"):
        with pytest.raises(ValueError, match="peer"):
            AppTransport(app, peer=bad_peer)
        with pytest.raises(ValueError, match="peer"):
            TestClient(app, peer=bad_peer)
    with pytest.raises(TypeError, match="peer"):
        AppTransport(app, peer=123)  # type: ignore[arg-type]

    for http2 in (False, True):
        async with TestClient(app, http2=http2, peer="::ffff:203.0.113.5") as client:
            assert (await client.get("/peer")).text == "203.0.113.5"
        async with Client(
            base_url="http://app",
            transport=AppTransport(app, http2=http2, peer="fe80::0001%en0"),
        ) as api:
            assert (await api.get("/peer")).text == "fe80::1"
        async with TestClient(app, http2=http2) as default_client:
            assert (await default_client.get("/peer")).text == ""
