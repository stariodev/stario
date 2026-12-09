"""HTTP/2 network tests on uvloop, and deadlines on a real clock.

The tests of `test_net_h2` that need no virtual clock, again on
`uvloop.Loop` (`conftest.py` picks the loop for this module): `start_tls`
with the ALPN hand-over, the per-loop state and the tick must work there.
"""

from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("uvloop")

from stario.http.client import Client, Transport
from tests.client.net import Served
from tests.client.test_net_h2 import (  # noqa: F401  (collected here again)
    h2c,
    server,
    test_a_connection_error_fails_every_stream_with_a_clear_error,
    test_a_large_body_is_not_throttled_either_way,
    test_a_second_connection_opens_at_the_servers_stream_limit,
    test_alpn_works_through_a_connect_tunnel,
    test_any_other_reset_fails_that_request_only,
    test_closing_the_transport_fails_running_http2_requests_clearly,
    test_compressed_bodies_are_decoded_over_http2,
    test_concurrent_first_requests_make_one_dial,
    test_concurrent_requests_share_one_connection_and_get_their_own_answers,
    test_goaway_above_the_last_id_is_retried_on_a_new_connection_any_method,
    test_redirects_and_cookies_over_http2,
    test_refused_stream_is_retried_once,
    test_tls_alpn_picks_h2_and_http2_false_offers_only_http11,
)

pytestmark = pytest.mark.usefixtures("no_leaks")


async def test_this_module_runs_on_uvloop() -> None:
    import uvloop

    assert isinstance(asyncio.get_running_loop(), uvloop.Loop)


async def test_a_deadline_resets_the_stream_on_a_real_clock(server: Served) -> None:  # noqa: F811
    async with h2c(server.base) as api:
        loop = asyncio.get_running_loop()
        started = loop.time()
        with pytest.raises(TimeoutError):
            await api.get("/slow", params={"s": "60"}, timeout=0.4)
        took = loop.time() - started
        # Never early; at most one tick (1 s) late. libuv's clock counts
        # whole milliseconds: 0.4 s on it can read 0.39999999999997726 as
        # a difference of two large floats.
        assert 0.4 - 1e-9 <= took < 1.6
        assert (await api.get("/tag", params={"id": "next"})).json()["id"] == "next"
        assert server.accepted == 1


async def test_the_idle_timeout_on_a_real_clock(server: Served) -> None:  # noqa: F811
    transport = Transport(cleartext_http2=True)
    async with Client(base_url=server.base, transport=transport) as api:
        loop = asyncio.get_running_loop()
        async with api.stream(
            "GET", "/drip", params={"n": "3", "gap": "60"}, stall_timeout=0.3
        ) as r:
            started = loop.time()
            with pytest.raises(TimeoutError, match="stall_timeout"):
                await r.body()
            assert loop.time() - started < 1.5
        assert server.accepted == 1
