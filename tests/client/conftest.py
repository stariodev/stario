"""Client tests run on a clock that jumps over timer waits (`VirtualTimeLoop`).

A 30 s deadline costs milliseconds of wall time, and the margins are exact.
"""

import stario as _stario  # noqa: F401
from stario.testing import VirtualTimeLoop
from tests.client.net import certs, no_leaks  # noqa: F401  (fixtures)


def pytest_asyncio_loop_factories(config, item):
    if item.module.__name__.endswith(("test_net_uvloop", "test_net_h2_uvloop")):
        import uvloop

        return {"uvloop": uvloop.Loop}
    return {"virtual_time": VirtualTimeLoop}
