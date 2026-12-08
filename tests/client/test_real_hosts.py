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
    assert version == "HTTP/1.1"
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
