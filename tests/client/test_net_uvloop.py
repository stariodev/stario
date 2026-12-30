"""Network tests on uvloop (skipped when it is not installed).

The same tests as `test_net` and `test_net_tls` (those that need no
virtual clock), on `uvloop.Loop`: the per-loop attribute, `start_tls`, the
tick and the loop-shutdown hook must work there too. `conftest.py` picks
the loop for this module.
"""

from __future__ import annotations

import asyncio
import threading

import pytest

pytest.importorskip("uvloop")

from tests.client.net import TIMER_SLACK
from tests.client.test_go_alignment import (  # noqa: F401  (keepalive on uvloop's sockets)
    test_so_keepalive_is_set_on_a_real_socket,
    test_so_keepalive_is_set_on_http2_and_tls_sockets,
    test_so_keepalive_is_set_through_a_connect_proxy,
)
from tests.client.test_net import (  # noqa: F401  (collected here again)
    server,
    test_a_connection_is_reused_after_a_whole_response,
    test_a_draining_server_closes_idle_client_connections,
    test_a_response_not_read_to_the_end_closes_its_connection,
    test_a_shared_transport_is_closed_by_its_owner,
    test_a_stream_read_to_the_end_keeps_its_connection,
    test_accept_encoding_is_added_unless_the_caller_set_it,
    test_client_exit_closes_its_connections,
    test_compressed_bodies_are_decoded,
    test_get_and_post_over_tcp,
    test_parallel_requests_open_parallel_connections,
    test_refused_connection_is_a_connect_error,
    test_the_per_host_limit_holds_and_requests_wait,
)
from tests.client.test_net_tls import (  # noqa: F401
    test_a_certificate_from_the_trusted_ca_works_and_h2_is_used,
    test_a_trailing_dot_is_dropped_for_sni_and_verification,
    test_an_untrusted_certificate_is_refused,
    test_sni_is_sent_and_the_host_name_is_checked,
)

pytestmark = pytest.mark.usefixtures("no_leaks")


async def test_this_module_runs_on_uvloop() -> None:
    import uvloop

    assert isinstance(asyncio.get_running_loop(), uvloop.Loop)


# -- on uvloop's real clock: a deadline, the idle timeout, the finalizer, the end


async def _silent(raw: object, reader: asyncio.StreamReader, writer: object) -> None:
    await reader.read()


async def test_a_deadline_fires_on_uvloop() -> None:
    from stario.http.client import Client
    from tests.client.net import serve_raw

    async with serve_raw(_silent) as raw, Client(base_url=raw.base) as api:
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        with pytest.raises(TimeoutError, match="No complete response"):
            await api.get("/", timeout=0.5)
        assert 0.5 - TIMER_SLACK <= loop.time() - t0 <= 3.0


async def test_the_idle_timeout_fires_on_uvloop() -> None:
    from stario.http.client import Client
    from tests.client.net import serve_raw

    async with (
        serve_raw(_silent) as raw,
        Client(base_url=raw.base, timeout=None) as api,
    ):
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        with pytest.raises(TimeoutError, match="stall_timeout"):
            async with api.stream("GET", "/", stall_timeout=0.3):
                pass
        assert 0.3 - TIMER_SLACK <= loop.time() - t0 <= 3.0


async def test_the_finalizer_runs_on_uvloop() -> None:
    from stario.http.client import Client, Transport
    from tests.client.net import serve_app, settle
    from tests.client.test_net import echo_app

    transport = Transport(max_connections_per_host=1)
    async with (
        serve_app(echo_app()) as served,
        Client(base_url=served.base, transport=transport, timeout=None) as api,
    ):
        held = [await api.send(api.build_request("GET", "/echo"))]
        with pytest.warns(ResourceWarning, match=r"client\.stream"):
            held.clear()
        await settle(1)
        assert (await api.get("/echo", timeout=5.0)).status_code == 200
    await transport.aclose()


def test_a_uvloop_that_ends_closes_its_connections() -> None:
    import uvloop

    from stario.http.client import Client
    from tests.client.net import open_fds, serve_app
    from tests.client.test_net import echo_app

    seen: dict[str, object] = {}

    def run() -> None:
        async def job() -> None:
            async with serve_app(echo_app()) as served:
                api = Client(base_url=served.base)  # never closed
                await api.get("/echo")
                seen["api"] = api
                seen["before"] = repr(api)

        uvloop.run(job())

    run()  # warm-up: libuv's spare descriptor, the resolver
    before = open_fds()
    thread = threading.Thread(target=run)
    thread.start()
    thread.join(30)
    assert "connections=1" in str(seen["before"])
    assert "loops=0 connections=0" in repr(seen["api"])
    assert open_fds() - before == set()
