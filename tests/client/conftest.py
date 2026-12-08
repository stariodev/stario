"""Client tests run on a clock that jumps over timer waits (`VirtualTimeLoop`).

A 30 s deadline costs milliseconds of wall time, and the margins are exact.
"""

import stario as _stario  # noqa: F401
from stario.testing import VirtualTimeLoop


def pytest_asyncio_loop_factories(config, item):
    return {"virtual_time": VirtualTimeLoop}
