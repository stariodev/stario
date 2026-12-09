"""Proxies: `CONNECT` for https, absolute form for http, the environment and `NO_PROXY`.

The proxy is written here (`tests.client.net.connect_proxy`): it sends every
target to one local server, so a made-up host name reaches it through the
proxy and fails without it.
"""

from __future__ import annotations

import asyncio
import base64
import socket
from typing import Any

import pytest

from stario import App, Context, Route, Writer
from stario.http.client import Client, ConnectError, Transport
from stario.http.client._proxy import Proxy, ProxyRules, _Bypass
from tests.client.net import Certs, connect_proxy, serve_app

pytestmark = pytest.mark.usefixtures("no_leaks")

CREDENTIALS = "Basic " + base64.b64encode(b"alice:s3cret").decode()


def headers_app() -> App:
    app = App()

    async def show(c: Context, w: Writer) -> None:
        w.json(
            {
                "host": c.req.headers.get("host"),
                "proxy_authorization": c.req.headers.get("proxy-authorization"),
                "path": c.req.path,
            }
        )

    app.add(Route("GET /show"), show)
    return app


@pytest.fixture
async def no_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Made-up host names fail at once (only the proxy knows where they go)."""
    loop = asyncio.get_running_loop()
    real = loop.getaddrinfo

    async def lookup(host: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(host, str) and host.endswith(".test"):
            raise socket.gaierror(socket.EAI_NONAME, "not known")
        return await real(host, *args, **kwargs)

    monkeypatch.setattr(loop, "getaddrinfo", lookup)


async def test_https_goes_through_connect_and_credentials_stay_with_the_proxy(
    certs: Certs,
) -> None:
    async with (
        serve_app(headers_app(), tls=certs.server_context()) as served,
        connect_proxy(served.port) as proxy,
    ):
        url = f"http://alice:s3cret@127.0.0.1:{proxy.port}"
        transport = Transport(tls=certs.client_context(), proxy=url)
        async with Client(
            base_url=f"https://localhost:{served.port}", transport=transport
        ) as api:
            r = await api.get("/show")
            assert r.json()["proxy_authorization"] is None  # never reached the target
            assert r.json()["host"] == f"localhost:{served.port}"
            await api.get("/show")  # the tunnel is reused
        await transport.aclose()
    assert len(proxy.heads) == 1
    head = proxy.heads[0].decode()
    assert head.startswith(f"CONNECT localhost:{served.port} HTTP/1.1\r\n")
    assert f"proxy-authorization: {CREDENTIALS}\r\n" in head


async def test_http_goes_to_the_proxy_in_absolute_form(no_dns: None) -> None:
    async with (
        serve_app(headers_app()) as served,
        connect_proxy(served.port) as proxy,
    ):
        transport = Transport(proxy=f"http://alice:s3cret@127.0.0.1:{proxy.port}")
        async with Client(
            base_url="http://api.example.test:8080", transport=transport
        ) as api:
            r = await api.get("/show", params={"q": "1"})
            assert r.json() == {
                "host": "api.example.test:8080",
                "proxy_authorization": None,
                "path": "/show",
            }
            # The request's own headers were not changed.
            assert "proxy-authorization" not in r.request.headers
        await transport.aclose()
    head = proxy.heads[0].decode()
    assert head.startswith("GET http://api.example.test:8080/show?q=1 HTTP/1.1\r\n")
    assert f"proxy-authorization: {CREDENTIALS}\r\n" in head


async def test_a_redirect_never_carries_proxy_credentials(certs: Certs) -> None:
    app = headers_app()

    async def hop(c: Context, w: Writer) -> None:
        w.redirect("/show")

    app.add(Route("GET /hop"), hop)
    async with (
        serve_app(app, tls=certs.server_context()) as served,
        connect_proxy(served.port) as proxy,
    ):
        transport = Transport(
            tls=certs.client_context(),
            proxy=f"http://alice:s3cret@127.0.0.1:{proxy.port}",
        )
        async with Client(
            base_url=f"https://localhost:{served.port}",
            transport=transport,
            follow_redirects=True,
        ) as api:
            r = await api.get("/hop")
            assert r.json()["proxy_authorization"] is None
        await transport.aclose()


@pytest.mark.parametrize(
    ("answer", "match"),
    [
        (b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n", "credentials"),
        (b"HTTP/1.1 403 Forbidden\r\n\r\n", "refused CONNECT"),
        (b"HTTP/1.1 200 OK\r\n\r\nextra", "after its CONNECT answer"),
        (b"SSH-2.0-OpenSSH\r\n\r\n", "refused CONNECT"),
        (b"HTTP/1.1 200 OK\r\nx: " + b"a" * 20000, "head over"),
    ],
)
async def test_a_refusing_proxy_is_a_connect_error(
    certs: Certs, answer: bytes, match: str
) -> None:
    async with connect_proxy(1, answer=answer) as proxy:
        transport = Transport(tls=certs.client_context(), proxy=proxy.url)
        async with Client(base_url="https://localhost:1", transport=transport) as api:
            with pytest.raises(ConnectError, match=match):
                await api.get("/")
            assert "connections=0" in repr(api)
        await transport.aclose()


async def test_a_connect_answer_split_byte_by_byte(certs: Certs) -> None:
    async with (
        serve_app(headers_app(), tls=certs.server_context()) as served,
        connect_proxy(served.port, byte_by_byte=True) as proxy,
    ):
        transport = Transport(tls=certs.client_context(), proxy=proxy.url)
        async with Client(
            base_url=f"https://localhost:{served.port}", transport=transport
        ) as api:
            assert (await api.get("/show")).status_code == 200
        await transport.aclose()


# -- the environment ---------------------------------------------------------


async def test_the_environment_is_read_once_when_the_transport_opens(
    monkeypatch: pytest.MonkeyPatch, no_dns: None
) -> None:
    async with (
        serve_app(headers_app()) as served,
        connect_proxy(served.port) as proxy,
    ):
        monkeypatch.setenv("HTTP_PROXY", proxy.url)
        monkeypatch.setenv("NO_PROXY", "skip.test")
        transport = Transport()
        monkeypatch.delenv("HTTP_PROXY")  # too late: already read
        async with Client(transport=transport) as api:
            r = await api.get("http://api.example.test/show")
            assert r.json()["host"] == "api.example.test"
            # NO_PROXY: direct, so the made-up name does not resolve.
            with pytest.raises(ConnectError, match="resolve"):
                await api.get("http://www.skip.test/show")
            # Loopback never goes through a proxy from the environment.
            r = await api.get(f"{served.base}/show")
            assert r.json()["host"] == f"127.0.0.1:{served.port}"
        await transport.aclose()
    assert len(proxy.heads) == 1


async def test_trust_env_false_ignores_the_environment(
    monkeypatch: pytest.MonkeyPatch, no_dns: None
) -> None:
    async with (
        serve_app(headers_app()) as served,
        connect_proxy(served.port) as proxy,
    ):
        monkeypatch.setenv("HTTP_PROXY", proxy.url)
        transport = Transport(trust_env=False)
        async with Client(transport=transport) as api:
            with pytest.raises(ConnectError, match="resolve"):
                await api.get("http://api.example.test/show")
        await transport.aclose()
    assert proxy.heads == []


async def test_a_bad_proxy_in_the_environment_fails_only_the_requests_that_use_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "socks5://user:pw@127.0.0.1:1080")
    transport = Transport()  # does not raise
    async with Client(transport=transport) as api:
        with pytest.raises(ConnectError, match="not an http:// proxy") as info:
            await api.get("https://example.test/")
    assert "pw" not in str(info.value)  # credentials never in an error
    await transport.aclose()


def test_lowercase_wins_and_httpoxy_is_ignored() -> None:
    env = {"HTTP_PROXY": "http://upper:1", "http_proxy": "http://lower:2"}
    route = ProxyRules(None, True, env).for_origin("http", "example.com", 80)
    assert route is not None
    assert route.host == "lower"
    cgi = {"HTTP_PROXY": "http://evil:1", "REQUEST_METHOD": "GET"}
    assert ProxyRules(None, True, cgi).for_origin("http", "example.com", 80) is None
    both = {"HTTPS_PROXY": "http://p:3"}
    rules = ProxyRules(None, True, both)
    assert rules.for_origin("http", "example.com", 80) is None
    https = rules.for_origin("https", "example.com", 443)
    assert https is not None
    assert https.port == 3


def test_an_explicit_proxy_applies_to_every_request() -> None:
    rules = ProxyRules("127.0.0.1:3128", True, {"NO_PROXY": "*"})
    for host in ("localhost", "127.0.0.1", "example.com"):
        assert rules.for_origin("https", host, 443) is not None


def test_proxy_credentials_are_percent_decoded() -> None:
    proxy = Proxy("http://al%40ce:p%3Ass@proxy.example:8080")
    assert proxy.authorization == b"Basic " + base64.b64encode(b"al@ce:p:ss")
    assert "p%3Ass" not in repr(proxy)
    assert (proxy.host, proxy.port) == ("proxy.example", 8080)


@pytest.mark.parametrize(
    ("no_proxy", "host", "port", "bypass"),
    [
        ("*", "anything.example", 443, True),
        ("example.com", "example.com", 443, True),
        ("example.com", "api.example.com", 443, True),
        ("example.com", "notexample.com", 443, False),
        (".example.com", "example.com", 443, False),
        (".example.com", "api.example.com", 443, True),
        ("*.example.com", "api.example.com", 443, True),
        ("*.example.com", "example.com", 443, False),
        ("EXAMPLE.com", "Api.Example.COM", 443, True),
        ("example.com.", "api.example.com", 443, True),
        ("example.com:8443", "example.com", 8443, True),
        ("example.com:8443", "example.com", 443, False),
        ("10.0.0.0/8", "10.1.2.3", 80, True),
        ("10.0.0.0/8", "11.1.2.3", 80, False),
        ("192.168.1.5", "192.168.1.5", 80, True),
        ("192.168.1.5:8080", "192.168.1.5", 80, False),
        ("192.168.1.5:8080", "192.168.1.5", 8080, True),
        ("::1", "::1", 80, True),
        ("[2001:db8::1]:443", "2001:db8::1", 443, True),
        ("2001:db8::/32", "2001:db8::5", 443, True),
        (" a.test , ,b.test ", "b.test", 80, True),
        ("", "example.com", 80, False),
        ("example.com", "10.0.0.1", 80, False),
    ],
)
def test_no_proxy_matching(no_proxy: str, host: str, port: int, bypass: bool) -> None:
    assert _Bypass(no_proxy).matches(host, port) is bypass


# -- hosts are checked in the transport itself ---------------------------------


@pytest.mark.parametrize("host", ["a b", "a\x0bb", "a\x00b", "a\rb", "a\tb", "a\x7fb"])
async def test_a_bad_host_on_a_hand_built_request_never_reaches_the_proxy(
    host: str,
) -> None:
    from stario.http.client import Request

    async with connect_proxy(1) as proxy:
        transport = Transport(proxy=proxy.url)
        async with Client(transport=transport) as api:
            with pytest.raises(ValueError, match=r"host|control character"):
                await api.send(Request("GET", f"https://{host}/"))
        await transport.aclose()
    assert proxy.heads == []


async def test_an_international_host_is_idna_encoded_by_the_transport() -> None:
    from stario.http.client import Request

    answer = b"HTTP/1.1 403 Forbidden\r\n\r\n"
    async with connect_proxy(1, answer=answer) as proxy:
        transport = Transport(proxy=proxy.url)
        async with Client(transport=transport) as api:
            with pytest.raises(ConnectError, match="refused CONNECT"):
                await api.send(Request("GET", "https://zaż.pl/"))
            with pytest.raises(ValueError, match="IDNA"):
                await api.send(Request("GET", "https://faß.de/"))
        await transport.aclose()
    expected = "zaż.pl".encode("idna")
    assert proxy.heads[0].startswith(b"CONNECT " + expected + b":443 HTTP/1.1\r\n")
    assert len(proxy.heads) == 1


def test_an_empty_variable_counts_as_unset() -> None:
    env = {"HTTPS_PROXY": "http://upper:1", "https_proxy": ""}
    proxy = ProxyRules(None, True, env).for_origin("https", "example.com", 443)
    assert proxy is not None
    assert proxy.host == "upper"
    assert (
        ProxyRules(None, True, {"HTTPS_PROXY": "  "}).for_origin(
            "https", "example.com", 443
        )
        is None
    )


def test_the_repr_of_an_ipv6_proxy() -> None:
    proxy = Proxy("http://[::1]:3128")
    assert proxy.url == "http://[::1]:3128"
    assert (proxy.host, proxy.port) == ("::1", 3128)


@pytest.mark.parametrize(
    "url", ["https://example.test:0/", "http://127.0.0.1:0/x", "http://[::1]:0/"]
)
async def test_port_zero_is_refused_on_every_path(url: str) -> None:
    from stario.http.client import Request

    async with Client() as api:
        with pytest.raises(ValueError, match="port 0"):
            await api.get(url)
        with pytest.raises(ValueError, match="port 0"):
            await api.send(Request("GET", url))


@pytest.mark.parametrize("host", ["ho​st.test", "­host.test", "host⁠.test", "ho﻿st.test"])
async def test_a_host_with_an_invisible_character_is_refused(host: str) -> None:
    from stario.http.client import Request

    async with connect_proxy(1) as proxy:
        transport = Transport(proxy=proxy.url)
        async with Client(transport=transport) as api:
            with pytest.raises(ValueError, match="invisible character"):
                await api.get(f"https://{host}/")
            with pytest.raises(ValueError, match="invisible character"):
                await api.send(Request("GET", f"https://{host}/"))
        await transport.aclose()
    assert proxy.heads == []
