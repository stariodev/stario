"""What lets one `Client` serve every event loop (design, section 7).

These run on any build. `tests/test_client_threads.py` runs the loops in
parallel on a free-threaded one.

- Policy and transport settings are fixed once open; `derive()` changes them.
- Whether a client is shared (made immortal on a free-threaded build): by
  default only in the bootstrap of a server with several worker loops.
- Plain URLs are read in C (no urllib cache, which every loop would queue
  on) with the same result as urllib.
- Races between loops that a test can force in order: the cookie jar's
  `Secure` rule against a concurrent write, and a loop opening its state
  while another thread closes the transport.
- A response is read on its own loop.
"""

from __future__ import annotations

import asyncio
import contextlib
import subprocess
import sys
import threading
from io import StringIO
from typing import Any
from urllib.parse import urlsplit

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from stario import App, Route
from stario.http.client import (
    AppTransport,
    Client,
    ClientError,
    CookieJar,
    Request,
    Response,
    Transport,
)
from stario.http.client import _transport as transport_module
from stario.http.client._client import is_shared
from stario.http.client._errors import _ForeignLoopError
from stario.http.client._h1 import wire_target
from stario.http.client._url import absolute_url, urllib_absolute_url
from stario.http.compression import CompressionConfig
from stario.http.config import ServerConfig
from stario.http.headers import Headers
from stario.http.server import Server, reuseport_supported
from stario.http.sharing import bootstrap_loops, mark_bootstrap, unmark_bootstrap
from stario.telemetry.json import JsonTracer
from stario_cython.client import plain_url, split_plain
from stario_cython.exchange import FREE_THREADED
from tests.client.net import free_port, serve_app

# -- fixed policy -------------------------------------------------------------


async def test_client_policy_is_fixed_once_open() -> None:
    client = Client(base_url="https://api.example.com", timeout=5.0)
    for name, value in (
        ("base_url", "https://evil.example"),
        ("timeout", 1.0),
        ("cookies", None),
        ("transport", None),
        ("_headers", ()),
    ):
        with pytest.raises(AttributeError, match=r"derive\("):
            setattr(client, name, value)
    assert client.timeout == 5.0
    other = client.derive(timeout=1.0)
    assert other.timeout == 1.0
    assert other.transport is client.transport
    await client.aclose()  # closing is the one change allowed
    with pytest.raises(ClientError, match="closed"):
        await client.get("/x")


def test_the_constructors_keep_their_signatures() -> None:
    """The `Shared` metaclass does not hide what `Client(...)` takes."""
    import inspect

    assert list(inspect.signature(Client).parameters)[:2] == ["base_url", "headers"]
    assert "shared" in inspect.signature(Client).parameters
    assert "tls" in inspect.signature(Transport).parameters


def test_fixed_policy_covers_deletes_and_copies_of_what_the_caller_holds() -> None:
    params = {"q": "dune"}
    client = Client(base_url="https://api.example.com", params=params)
    params["q"] = "changed"  # the caller's dict is not the client's
    assert client.build_request("GET", "/b").url == "https://api.example.com/b?q=dune"
    with pytest.raises(AttributeError, match=r"derive\(timeout="):
        del client.timeout
    assert client.timeout == 30.0
    with pytest.raises(AttributeError, match="cannot be changed"):
        del client.transport.connect_timeout  # type: ignore[union-attr]


def test_fixed_policy_says_what_to_do_instead() -> None:
    client = Client()
    # A key derive() takes: derive is the way.
    with pytest.raises(AttributeError, match=r"derive\(max_redirects="):
        client.max_redirects = 1  # type: ignore[misc]
    # Anything else: no derive() hint; for a test, a transport or the class.
    with pytest.raises(AttributeError) as caught:
        client.token = "t"  # type: ignore[attr-defined]
    assert "derive" not in str(caught.value)
    assert "transport=AppTransport(app)" in str(caught.value)
    from unittest import mock

    async def fake(*args: Any, **kwargs: Any) -> None:
        return None

    with (
        pytest.raises(AttributeError, match=r"mock\.patch\.object\(Client, 'get'"),
        mock.patch.object(client, "get", fake),
    ):
        pass
    with mock.patch.object(Client, "get", fake):  # what the message suggests
        assert client.get is not None


def test_a_subclass_and_an_abstract_base_still_work() -> None:
    """Policy is fixed after the whole construction, a subclass's included."""
    import abc

    class WithToken(Client):
        def __init__(self, token: str, **kw: Any) -> None:
            super().__init__(**kw)
            self.token = token  # after super().__init__(): still building

    made = WithToken("t", base_url="https://api.example.com")
    assert made.token == "t"
    with pytest.raises(AttributeError):
        made.token = "other"

    class Service(Client, abc.ABC):
        @abc.abstractmethod
        def name(self) -> str: ...

    class Books(Service):
        def name(self) -> str:
            return "books"

    with pytest.raises(TypeError, match="abstract"):
        Service()  # type: ignore[abstract]
    assert Books().name() == "books"


def test_transport_settings_are_fixed_once_built() -> None:
    transport = Transport(connect_timeout=3.0)
    with pytest.raises(AttributeError, match="Build another Transport"):
        transport.connect_timeout = 1.0  # type: ignore[misc]
    with pytest.raises(AttributeError):
        transport.tls = None  # type: ignore[assignment]
    assert transport.connect_timeout == 3.0


# -- who is shared -----------------------------------------------------------------


def test_shared_follows_the_build_and_the_bootstrap() -> None:
    assert bootstrap_loops() == 1
    assert is_shared(False) is False
    assert is_shared(None) is False  # outside a bootstrap
    assert is_shared(True) is FREE_THREADED
    seen: dict[str, Any] = {}

    async def bootstrap() -> None:
        token = mark_bootstrap(4)
        try:
            seen["bootstrap"] = (bootstrap_loops(), is_shared(None), is_shared(False))

            async def started_by_bootstrap() -> int:
                return bootstrap_loops()

            # A task that bootstrap starts copies its context, not its mark.
            seen["task"] = await asyncio.create_task(started_by_bootstrap())
            # Nor does another thread, or another loop, see it.
            seen["thread"] = await asyncio.to_thread(bootstrap_loops)
        finally:
            unmark_bootstrap(token)
        seen["after"] = bootstrap_loops()

    asyncio.run(bootstrap())
    assert seen == {
        "bootstrap": (4, FREE_THREADED, False),
        "task": 1,
        "thread": 1,
        "after": 1,
    }
    assert bootstrap_loops() == 1


async def test_the_server_marks_only_bootstrap_as_shared(
    monkeypatch: pytest.MonkeyPatch, no_leaks: None
) -> None:
    """With several worker loops, bootstrap sees them; handlers do not.

    The server and the caller run on real loops in threads of their own
    (this test's loop keeps virtual time).
    """
    if not reuseport_supported(unix=False):
        pytest.skip("SO_REUSEPORT is required for STARIO_THREADS>1")
    monkeypatch.setenv("STARIO_THREADS_ALLOW_GIL", "1")
    port = free_port()
    seen: dict[str, int] = {}
    apps: list[App] = []

    async def bootstrap(app: App, span: Any):
        apps.append(app)
        seen["bootstrap"] = bootstrap_loops()

        async def handler(c: Any, w: Any) -> None:
            seen["handler"] = bootstrap_loops()
            w.text("ok")

        app.add(Route("GET", "/"), handler)
        yield
        seen["teardown"] = bootstrap_loops()

    server = Server(
        bootstrap,
        JsonTracer(StringIO()),
        config=ServerConfig(
            host="127.0.0.1", port=port, graceful_shutdown_timeout=0.5, threads=2
        ),
    )
    errors: list[BaseException] = []

    def serve() -> None:
        try:
            with server.tracer:
                asyncio.run(server.serve())
        except BaseException as exc:
            errors.append(exc)

    async def call() -> str:
        async with Client(base_url=f"http://127.0.0.1:{port}") as client:
            for _ in range(200):
                try:
                    return (await client.get("/")).text
                except ClientError:
                    await asyncio.sleep(0.02)
        raise AssertionError("the server did not answer")

    thread = threading.Thread(target=serve)
    thread.start()
    try:
        assert await asyncio.to_thread(asyncio.run, call()) == "ok"
    finally:
        for _ in range(500):
            if apps:
                break
            await asyncio.to_thread(threading.Event().wait, 0.01)
        apps[0].signal_shutdown()
        await asyncio.to_thread(thread.join, 10)
    assert not thread.is_alive()
    assert errors == []
    assert seen == {"bootstrap": 2, "handler": 1, "teardown": 1}
    assert bootstrap_loops() == 1


# -- plain URLs ----------------------------------------------------------------

_HOSTS = st.sampled_from(
    [
        "h",
        "example.com",
        "Example.COM",
        "a-b.c_d",
        "127.0.0.1",
        "x.y.z",
        "[::1]",
        "u@h",
        "ü.de",
        "",
    ]
)
_PORTS = st.sampled_from(
    ["", ":80", ":8080", ":0", ":65535", ":65536", ":080", ":", ":x", ":000443"]
)
_PATH = st.text(alphabet="/ab%7e.!$&'()*+,;=:@~-_ ?#\\\té[]", max_size=12)
_SCHEMES = st.sampled_from(["http://", "https://", "HTTP://", "ftp://", "http:/", ""])


@settings(max_examples=3000, deadline=None)
@given(_SCHEMES, _HOSTS, _PORTS, _PATH)
def test_plain_urls_read_in_c_match_urllib(
    scheme: str, host: str, port: str, rest: str
) -> None:
    url = scheme + host + port + rest
    plain = plain_url(url)
    try:
        expected: str | None = urllib_absolute_url(url)
    except ValueError:
        expected = None
    if plain is not None:
        assert plain == expected, url
        assert absolute_url(url) == expected
    split = split_plain(url)
    assert (split is None) == (plain is None), url
    if split is not None:
        parts = urlsplit(url)
        target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        assert split == (
            parts.scheme,
            parts.hostname,
            parts.port or (443 if parts.scheme == "https" else 80),
            parts.netloc.encode("ascii"),
            target.encode("ascii"),
        ), url
        assert wire_target(url) == (split[4], split[3])


def test_plain_urls_with_params() -> None:
    assert absolute_url("http://h/p", [{"a": "1"}]) == "http://h/p?a=1"
    assert absolute_url("http://h/p?x=1", [{"a": "b c"}]) == "http://h/p?x=1&a=b+c"
    assert absolute_url("http://h", [{}]) == "http://h/"
    assert absolute_url("http://h/p?", [None]) == "http://h/p"


# -- races forced in order ------------------------------------------------------


def test_an_insecure_response_cannot_replace_a_secure_cookie_set_meanwhile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The `Secure` rule is decided against the snapshot the change replaces.

    Another loop stores a `Secure` cookie between this response's check and
    its write: the insecure write must still lose.
    """
    jar = CookieJar()
    original = CookieJar._apply
    raced = False

    def apply(self: CookieJar, *args: Any, **kwargs: Any) -> None:
        nonlocal raced
        if not raced:
            raced = True  # another loop wins the race, just before this write
            jar.store("example.com", "/", True, ["sid=secure; Secure"])
        original(self, *args, **kwargs)

    monkeypatch.setattr(CookieJar, "_apply", apply)
    jar.store("example.com", "/", False, ["sid=plain"])
    assert jar.cookies_for("example.com", "/", True) == [("sid", "secure")]


class _WatchedLock:
    """A transport's states lock that says when another thread comes for it."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._main = threading.get_ident()
        self.owner: int | None = None
        self.other_waits = threading.Event()

    def __enter__(self) -> None:
        if threading.get_ident() != self._main:
            self.other_waits.set()  # about to take it (or block on it)
        self._lock.acquire()
        self.owner = threading.get_ident()

    def __exit__(self, *exc: object) -> None:
        self.owner = None
        self._lock.release()


async def test_a_loop_opening_its_state_while_the_transport_closes(
    monkeypatch: pytest.MonkeyPatch, no_leaks: None
) -> None:
    """`aclose` on another thread either closes a new loop state or refuses it.

    The close starts while this loop builds its state: it must not miss it
    (a state it never lists would keep its connections after the close).
    The order is forced, not timed: when this loop holds the states lock
    (the fix), the close waits on it; when it does not, the close runs to
    its end before the state is registered.
    """
    transport = Transport()
    lock = _WatchedLock()
    object.__setattr__(transport, "_states_lock", lock)  # a test hook
    built: list[Any] = []
    real = transport_module.LoopState

    def racing_state(*args: Any, **kwargs: Any) -> Any:
        closer = threading.Thread(target=lambda: asyncio.run(transport.aclose()))
        closer.start()
        assert lock.other_waits.wait(5)
        if lock.owner != threading.get_ident():
            closer.join(5)  # nothing holds it back: it closes first
        state = real(*args, **kwargs)
        built.append((state, closer))
        return state

    monkeypatch.setattr(transport_module, "LoopState", racing_state)
    app = App()

    async def hello(c: Any, w: Any) -> None:
        w.text("hello")

    app.add(Route("GET", "/"), hello)
    async with (
        serve_app(app) as served,
        Client(base_url=served.base, transport=transport) as client,
    ):
        # The request may end before the close reaches this loop, or fail
        # with it; either is right. What may not happen is a state the close
        # never sees.
        with contextlib.suppress(ClientError):
            await client.get("/")
        ((state, closer),) = built
        await asyncio.to_thread(closer.join, 5)
        assert not closer.is_alive()
        assert state.closed
        with pytest.raises(ClientError, match="closed"):
            await client.get("/")
    assert transport.stats() == (0, 0, 0)


# -- a response belongs to its loop -----------------------------------------------


def _elsewhere(call: Any) -> BaseException | None:
    """Run `call()` (a coroutine) on a loop in another thread; what it raised."""
    failures: list[BaseException] = []

    def run() -> None:
        try:
            asyncio.run(call())
        except BaseException as exc:
            failures.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    thread.join(5)
    assert not thread.is_alive()
    return failures[0] if failures else None


@pytest.mark.parametrize("http2", [False, True], ids=["h1", "h2"])
async def test_a_response_is_read_and_closed_on_its_own_loop(
    http2: bool, no_leaks: None
) -> None:
    """Another loop can neither read nor close it, and changes nothing trying.

    The owner still reads the whole body, and the connection goes back to
    its pool: with one connection per host, the next request runs on it.
    """
    app = App()

    async def hello(c: Any, w: Any) -> None:
        w.text("hello" * 1000)

    app.add(Route("GET", "/"), hello)
    transport = Transport(
        max_connections_per_host=1, http2=http2, cleartext_http2=http2
    )
    async with (
        serve_app(app) as served,
        Client(base_url=served.base, transport=transport, timeout=5.0) as client,
    ):
        async with client.stream("GET", "/") as response:
            for call in (response.body, response.aclose):
                failure = _elsewhere(call)
                assert isinstance(failure, _ForeignLoopError)
                assert "another event loop" in str(failure)
            assert await response.body() == b"hello" * 1000
        assert (await client.get("/")).text == "hello" * 1000
        assert transport.stats() == (1, 1, 1)
        await transport.aclose()


async def test_a_refused_close_never_hides_the_owners_close(no_leaks: None) -> None:
    """A close from another loop is refused before the response changes.

    Ordered, not timed: the other loop's close is held inside the body (as
    if the owner's close came at that moment), then the owner closes. Had
    the refused close marked the response closed first, even for that
    moment, the owner's close would return without closing anything.
    """
    app = App()

    async def hello(c: Any, w: Any) -> None:
        w.text("hello" * 1000)

    app.add(Route("GET", "/"), hello)
    owner = threading.get_ident()
    async with (
        serve_app(app) as served,
        Client(base_url=served.base, transport=Transport(http2=False)) as client,
        client.stream("GET", "/") as response,
    ):
        body = response._body
        closed_by: list[int] = []
        settled = threading.Event()  # the other close is held, or done
        release = threading.Event()

        class Held:
            def __getattr__(self, name: str) -> Any:
                return getattr(body, name)

            async def close(self, *args: Any, **kwargs: Any) -> None:
                if threading.get_ident() != owner:
                    settled.set()
                    release.wait(5)
                else:
                    closed_by.append(owner)
                await body.close(*args, **kwargs)  # type: ignore[union-attr]

        response._body = Held()  # type: ignore[assignment]

        def elsewhere() -> None:
            try:
                asyncio.run(response.aclose())
            except _ForeignLoopError:
                pass
            finally:
                settled.set()

        thread = threading.Thread(target=elsewhere)
        thread.start()
        assert await asyncio.to_thread(settled.wait, 5)
        await response.aclose()  # the owner's one close
        release.set()
        await asyncio.to_thread(thread.join, 5)
        assert closed_by == [owner]


_LINES = b"".join(
    b"data: line %06d of a compressible body\n\n" % i for i in range(30000)
)


async def _owner_starts(response: Any, path: str) -> Any:
    """The owner's own reader, started: its decoder or buffer holds more."""
    if path == "iter_lines":
        reader: Any = response.iter_lines()
    elif path == "iter_events":
        reader = response.iter_events()
    else:
        reader = response.iter_bytes()
    first = await anext(reader)
    return reader, [first]


def _foreign(response: Any, path: str) -> Any:
    async def call() -> Any:
        if path == "body":
            return await response.body()
        if path == "aclose":
            return await response.aclose()
        return await anext(getattr(response, path)())

    return call


@pytest.mark.parametrize("kind", ["net-h1", "net-h2", "app-h1", "app-h2"])
@pytest.mark.parametrize(
    "path", ["body", "iter_bytes", "iter_lines", "iter_events", "aclose"]
)
async def test_a_foreign_read_leaves_the_owners_body_whole(
    path: str, kind: str, no_leaks: None
) -> None:
    """Every read and close from another loop is refused before it touches anything.

    The body is zstd-compressed and the owner has read its first piece, so
    the decoder (or the line and event buffer) holds more of it. A read
    from another loop must take none of it: the owner still gets every byte.
    Ordered, not timed: the other loop runs while the owner's reader waits.
    """
    app = App()

    async def big(c: Any, w: Any) -> None:
        w.respond(_LINES, b"text/plain", 200)

    app.add(Route("GET", "/"), big)
    http2 = kind.endswith("h2")
    compression = CompressionConfig(min_size=256)
    transport: Any = (
        AppTransport(app, compression=compression, http2=http2)
        if kind.startswith("app")
        else Transport(http2=http2, cleartext_http2=http2)
    )
    async with (
        serve_app(app, compression=compression) as served,
        Client(
            base_url="http://app" if kind.startswith("app") else served.base,
            transport=transport,
            timeout=10.0,
        ) as client,
        client.stream("GET", "/", headers={"accept-encoding": "zstd"}) as response,
    ):
        assert response.decoded_from == "zstd"
        reader, got = await _owner_starts(response, path)
        failure = _elsewhere(_foreign(response, path))
        assert isinstance(failure, _ForeignLoopError), failure
        got.extend([item async for item in reader])
        if path == "iter_lines":
            assert "\n".join(got) + "\n" == _LINES.decode()
        elif path == "iter_events":
            assert [e["data"] for e in got] == [
                f"line {i:06d} of a compressible body" for i in range(30000)
            ]
        else:
            assert b"".join(got) == _LINES
    if isinstance(transport, Transport):
        await transport.aclose()


class _Unowned:
    """A body that breaks the Body protocol on purpose: no `check_loop()`."""

    def __init__(self) -> None:
        self.closed: list[bool] = []

    async def next_chunk(self, deadline: Any, idle: Any) -> bytes | None:
        return None

    async def finish(self, deadline: Any) -> None:
        return None

    async def close(self, deadline: Any, failed: bool = False) -> None:
        self.closed.append(failed)


async def test_a_body_that_does_not_say_its_loop_is_refused() -> None:
    """Fail closed: a `Body` without `check_loop()` cannot be read; the
    owner's close still closes it, so its connection is not left open."""
    unowned = _Unowned()
    body: Any = unowned
    response = Response(200, Headers(), request=Request("GET", "http://h/"), body=body)
    with pytest.raises(ClientError, match="check_loop"):
        await response.body()
    assert unowned.closed == []
    await response.aclose()
    assert unowned.closed == [False]
    await response.aclose()  # once only
    assert unowned.closed == [False]


async def test_a_stream_of_a_body_without_check_loop_is_closed() -> None:
    """A read is refused, and the block's exit still ends the exchange: the
    body is closed and the stream's generator finishes (asyncio.run would
    otherwise report it at shutdown)."""
    bodies: list[_Unowned] = []

    async def send(request: Request) -> Response:
        bodies.append(_Unowned())
        body: Any = bodies[-1]
        return Response(200, Headers(), request=request, body=body)

    async with Client(transport=send) as client:
        with pytest.raises(ClientError, match="check_loop"):
            async with client.stream("GET", "http://h/") as response:
                await response.body()
        assert bodies[0].closed == [True]  # an abort: the read failed
        async with client.stream("GET", "http://h/"):
            pass
        assert bodies[1].closed == [False]
        with pytest.raises(ClientError, match="check_loop"):
            await client.get("http://h/")
        assert bodies[2].closed == [True]


def test_a_stream_of_a_body_without_check_loop_leaves_nothing_at_shutdown() -> None:
    code = (
        "import asyncio\n"
        "from stario.http.client import Client, Request, Response\n"
        "from stario.http.headers import Headers\n"
        "class Unowned:\n"
        "    async def next_chunk(self, deadline, idle): return None\n"
        "    async def finish(self, deadline): return None\n"
        "    async def close(self, deadline, failed=False): return None\n"
        "async def send(request):\n"
        "    return Response(200, Headers(), request=request, body=Unowned())\n"
        "async def main():\n"
        "    async with Client(transport=send) as client:\n"
        "        try:\n"
        "            async with client.stream('GET', 'http://h/') as r:\n"
        "                await r.body()\n"
        "        except Exception as exc:\n"
        "            print(type(exc).__name__)\n"
        "asyncio.run(main())\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "ClientError"
    assert done.stderr == ""


async def test_a_stream_block_left_from_another_loop_is_refused(
    no_leaks: None,
) -> None:
    """The block's exit checks the loop first; the owner's exit still closes."""
    app = App()

    async def hello(c: Any, w: Any) -> None:
        w.text("hello" * 1000)

    app.add(Route("GET", "/"), hello)
    transport = Transport(max_connections_per_host=1)
    async with (
        serve_app(app) as served,
        Client(base_url=served.base, transport=transport, timeout=5.0) as client,
    ):
        block = client.stream("GET", "/")
        response = await block.__aenter__()

        async def leave() -> None:
            await block.__aexit__(None, None, None)

        assert isinstance(_elsewhere(leave), _ForeignLoopError)
        await block.__aexit__(None, None, None)  # the owner's own exit
        assert response._closed
        # The one connection is free again: the next request runs.
        assert (await client.get("/")).text == "hello" * 1000
    await transport.aclose()
