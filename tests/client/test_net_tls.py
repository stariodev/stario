"""TLS: verified against a throwaway CA, never switched off; SNI; the 1.2 floor; ALPN.

The certificates come from the `openssl` command (`tests.client.net.Certs`).
"""

from __future__ import annotations

import asyncio
import re
import ssl
import warnings
from typing import Any

import pytest

from stario import App, Context, Route, Writer
from stario.http.client import Client, ConnectError, Transport, tls_context
from tests.client.net import Certs, serve_app, settle

pytestmark = pytest.mark.usefixtures("no_leaks")


def version_app() -> App:
    app = App()

    async def version(c: Context, w: Writer) -> None:
        w.text(f"{c.req.protocol_version}")

    app.add(Route("GET /"), version)
    return app


async def test_a_certificate_from_the_trusted_ca_works_and_h2_is_used(
    certs: Certs,
) -> None:
    # Stage 3: both sides offer h2 first, so HTTP/2 is used (stage 2 offered
    # only http/1.1); tls_context(http2=False) still gets HTTP/1.1.
    async with serve_app(version_app(), tls=certs.server_context()) as served:
        for context, version in (
            (certs.client_context(), "2"),
            (tls_context(cafile=certs.ca, http2=False), "1.1"),
        ):
            transport = Transport(tls=context, http2=version == "2")
            async with Client(
                base_url=f"https://127.0.0.1:{served.port}", transport=transport
            ) as api:
                r = await api.get("/")
                assert r.text == version
                assert r.http_version == ("HTTP/2" if version == "2" else "HTTP/1.1")
                assert (await api.get("/")).text == version
            await transport.aclose()
        assert served.accepted == 2  # each reused over TLS too
        await settle(2)


async def test_sni_is_sent_and_the_host_name_is_checked(certs: Certs) -> None:
    seen: list[str | None] = []
    context = certs.server_context()
    context.sni_callback = lambda sock, name, ctx: seen.append(name)  # type: ignore[assignment]
    async with serve_app(version_app(), tls=context) as served:
        transport = Transport(tls=certs.client_context())
        # `localhost` resolves to ::1 (nothing listens) and 127.0.0.1.
        async with Client(
            base_url=f"https://localhost:{served.port}", transport=transport
        ) as api:
            assert (await api.get("/")).status_code == 200
        await transport.aclose()
    assert seen == ["localhost"]


@pytest.mark.parametrize(
    ("leaf", "reason"),
    [
        # OpenSSL 1.1 says "self signed", 3.x "self-signed".
        ("self", "self.signed"),
        ("other", "match"),
        ("expired", "expired"),
    ],
)
async def test_an_untrusted_certificate_is_refused(
    certs: Certs, leaf: str, reason: str
) -> None:
    async with serve_app(version_app(), tls=certs.server_context(leaf)) as served:
        transport = Transport(tls=certs.client_context())
        async with Client(
            base_url=f"https://127.0.0.1:{served.port}", transport=transport
        ) as api:
            with pytest.raises(ConnectError, match="not valid") as info:
                await api.get("/")
            assert re.search(reason, str(info.value))
            assert "cafile" in str(info.value)  # how to fix it
            assert "connections=0" in repr(api)
        await transport.aclose()


async def test_the_system_trust_store_does_not_know_a_private_ca(certs: Certs) -> None:
    async with (
        serve_app(version_app(), tls=certs.server_context()) as served,
        Client(base_url=f"https://127.0.0.1:{served.port}") as api,
    ):
        with pytest.raises(ConnectError, match="not valid"):
            await api.get("/")


@pytest.mark.parametrize(
    "floor",
    [ssl.TLSVersion.TLSv1, ssl.TLSVersion.TLSv1_1, ssl.TLSVersion.MINIMUM_SUPPORTED],
)
def test_a_context_below_tls_1_2_is_refused(floor: ssl.TLSVersion) -> None:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)  # TLSv1 / 1.1 themselves
        context.minimum_version = floor
    with pytest.raises(ValueError, match=r"TLS 1\.2 floor"):
        Transport(tls=context)


def test_a_server_side_context_is_refused(certs: Certs) -> None:
    with pytest.raises(ValueError, match="server-side"):
        Transport(tls=certs.server_context())


def test_the_tls_context_helper() -> None:
    context = tls_context()
    assert context.minimum_version == ssl.TLSVersion.TLSv1_2
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname
    assert Transport().tls.minimum_version == ssl.TLSVersion.TLSv1_2


def test_the_default_context_checks_everything() -> None:
    context = tls_context()
    assert context.minimum_version == ssl.TLSVersion.TLSv1_2
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname
    transport = Transport()
    assert transport.tls.minimum_version >= ssl.TLSVersion.TLSv1_2
    assert transport.tls.check_hostname


@pytest.mark.parametrize("value", [False, "no-verify", 0])
def test_there_is_no_flag_that_turns_checking_off(value: Any) -> None:
    with pytest.raises(TypeError, match="no 'do not verify' flag"):
        Transport(tls=value)


async def test_a_callers_context_is_used_as_given_and_never_changed(
    certs: Certs,
) -> None:
    """A context offering h2 meets a server that prefers h2: the client speaks
    HTTP/2 (stage 3), refuses with http2=False, and the context still offers h2."""
    context = certs.client_context()
    context.set_alpn_protocols(["h2", "http/1.1"])
    async with serve_app(version_app(), tls=certs.server_context()) as served:
        transport = Transport(tls=context)
        async with Client(
            base_url=f"https://127.0.0.1:{served.port}", transport=transport
        ) as api:
            assert (await api.get("/")).text == "2"
        await transport.aclose()
        transport = Transport(tls=context, http2=False)
        async with Client(
            base_url=f"https://127.0.0.1:{served.port}", transport=transport
        ) as api:
            with pytest.raises(ConnectError, match="does not speak"):
                await api.get("/")
        await transport.aclose()
        # A plain handshake with the same context still negotiates h2.
        _, writer = await asyncio.open_connection(
            "127.0.0.1", served.port, ssl=context, server_hostname="127.0.0.1"
        )
        assert writer.get_extra_info("ssl_object").selected_alpn_protocol() == "h2"
        writer.transport.abort()


async def test_a_trailing_dot_is_dropped_for_sni_and_verification(certs: Certs) -> None:
    seen: list[str | None] = []
    context = certs.server_context()
    context.sni_callback = lambda sock, name, ctx: seen.append(name)  # type: ignore[assignment]
    app = App()

    async def host(c: Context, w: Writer) -> None:
        w.text(c.req.headers.get("host") or "")

    app.add(Route("GET /"), host)
    async with serve_app(app, tls=context) as served:
        transport = Transport(tls=certs.client_context())
        async with Client(
            base_url=f"https://localhost.:{served.port}", transport=transport
        ) as api:
            assert (await api.get("/")).text == f"localhost.:{served.port}"
        await transport.aclose()
    assert seen == ["localhost"]


async def test_a_plain_http_server_on_an_https_url_fails_cleanly(certs: Certs) -> None:
    async with serve_app(version_app()) as served:
        transport = Transport(tls=certs.client_context())
        async with Client(
            base_url=f"https://127.0.0.1:{served.port}", transport=transport
        ) as api:
            with pytest.raises(ConnectError, match="TLS handshake"):
                await api.get("/")
        await transport.aclose()


def test_a_context_that_does_not_verify_is_allowed_but_warned_about() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)  # PROTOCOL_TLS itself
        bare = ssl.SSLContext(ssl.PROTOCOL_TLS)  # CERT_NONE, no host check
        # A Python built with OpenSSL's own defaults (the CI runner's 3.14.4)
        # leaves the floor at MINIMUM_SUPPORTED, which the transport refuses.
        bare.minimum_version = ssl.TLSVersion.TLSv1_2
    with pytest.warns(UserWarning, match=r"does not check certificates.*tls_context"):
        Transport(tls=bare)
    names_only = tls_context()
    names_only.check_hostname = False
    with pytest.warns(UserWarning, match="does not check host names"):
        Transport(tls=names_only)


def test_checking_contexts_give_no_warning() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        Transport()
        Transport(tls=tls_context())
