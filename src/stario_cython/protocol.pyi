import asyncio
from typing import Any

from stario_cython.exchange import (
    Connections as Connections,
)
from stario_cython.exchange import (
    bind_loop_connections as bind_loop_connections,
)
from stario_cython.exchange import (
    loop_connections as loop_connections,
)

# Runtime base is asyncio.BufferedProtocol. data_received is implemented too,
# so the class also satisfies asyncio.Protocol.
class HttpProtocol(asyncio.Protocol):
    loop: asyncio.AbstractEventLoop
    transport: asyncio.Transport | None
    disconnect: asyncio.Future[None] | None
    closed: bool
    parse_mode: int
    last_task: asyncio.Task[Any] | None
    @property
    def h2_abandoned(self) -> int: ...
    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        app: Any,
        tracer: Any,
        compression: Any,
        connections: Connections,
        max_header_bytes: int = ...,
        max_body_bytes: int = ...,
        header_timeout: float = ...,
        keep_alive_timeout: float = ...,
        body_timeout: float = ...,
        max_pipelined_requests: int = ...,
        write_timeout: float = ...,
        timeout_cleanup: str | int | None = None,
    ) -> None: ...
    def data_received(self, data: bytes | bytearray | memoryview) -> None: ...
    def get_buffer(self, sizehint: int) -> memoryview: ...
    def buffer_updated(self, nbytes: int) -> None: ...
    def check_timeouts(self, now: float) -> None: ...
    def close_if_idle(self) -> bool: ...
