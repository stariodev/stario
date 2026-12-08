"""The network transport against public hosts. Opt-in: `STARIO_CLIENT_NETWORK=1`.

```bash
STARIO_CLIENT_NETWORK=1 uv run pytest tests/client/test_real_hosts.py -v
```

Runs on a plain asyncio loop (real DNS, real clock), not the virtual one.
"""

from __future__ import annotations

import asyncio
import os

import pytest

from stario.http.client import Client, ConnectError

pytestmark = pytest.mark.skipif(
    os.environ.get("STARIO_CLIENT_NETWORK") != "1",
    reason="set STARIO_CLIENT_NETWORK=1 to call public hosts",
)

HOSTS = [
    "https://example.com/",
    "https://www.google.com/",
    "https://www.cloudflare.com/",
    "https://api.github.com/",
    "https://pypi.org/simple/stario/",
]


@pytest.mark.parametrize("url", HOSTS)
def test_a_public_https_host(url: str) -> None:
    async def job() -> tuple[int, str, str | None, int]:
        async with Client(timeout=20.0, follow_redirects=True) as api:
            first = await api.get(url)
            again = await api.get(url)  # on the pooled connection
            assert again.status_code == first.status_code
            return (
                first.status_code,
                first.http_version,
                first.headers.get("content-encoding"),
                len(first.content),
            )

    status, version, _encoding, size = asyncio.run(job())
    assert status < 400
    assert version == "HTTP/2"  # stage 3; HTTP/1.1 with http2=False (below)
    assert size > 0


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("https://expired.badssl.com/", "expired"),
        ("https://wrong.host.badssl.com/", "match"),
        ("https://self-signed.badssl.com/", "self-signed"),
        ("https://untrusted-root.badssl.com/", "certificate"),
    ],
)
def test_a_bad_public_certificate_is_refused(url: str, reason: str) -> None:
    async def job() -> None:
        async with Client(timeout=20.0) as api:
            await api.get(url)

    with pytest.raises(ConnectError, match=reason):
        asyncio.run(job())


# -- HTTP/2 (stage 3) ------------------------------------------------------------


@pytest.mark.parametrize("url", HOSTS)
def test_a_public_https_host_over_http2(url: str) -> None:
    from stario.http.client import Transport

    async def job() -> tuple[str, str, int]:
        async with Client(timeout=20.0, follow_redirects=True) as api:
            first = await api.get(url)
            again = await api.get(url)
            assert again.status_code == first.status_code
            assert first.status_code < 400
        transport = Transport(http2=False)
        async with Client(
            timeout=20.0, follow_redirects=True, transport=transport
        ) as api:
            forced = await api.get(url)
            assert forced.status_code < 400
        return first.http_version, forced.http_version, len(first.content)

    version, forced, size = asyncio.run(job())
    assert version == "HTTP/2"
    assert forced == "HTTP/1.1"
    assert size > 0


def test_many_concurrent_requests_to_one_host_share_one_connection() -> None:
    from stario.http.client import Transport

    async def job() -> tuple[list[int], tuple[int, int, int], set[str]]:
        transport = Transport()
        async with Client(
            base_url="https://www.google.com", timeout=30.0, transport=transport
        ) as api:
            rs = await asyncio.gather(
                *(api.get("/robots.txt", params={"n": str(i)}) for i in range(50))
            )
            return (
                [r.status_code for r in rs],
                transport.stats(),
                {r.http_version for r in rs},
            )

    statuses, (loops, connections, _idle), versions = asyncio.run(job())
    assert set(statuses) == {200}
    assert versions == {"HTTP/2"}
    assert (loops, connections) == (1, 1)
