import asyncio
from typing import Any

from stario.http.headers import Headers

DEFAULT_MAX_HEADER_BYTES: int
FIRED_NONE: int
FIRED_EXCHANGE: int
FIRED_IDLE: int
FIRED_CONNECT: int
FIRED_UNREAD: int

class Deadline:
    """One request's deadlines, compared by the loop's tick."""

    at: float
    connect_at: float
    idle: float
    task: asyncio.Task[Any] | None
    fired: int
    on_expire: Any
    idle_on: bool
    def __init__(
        self,
        at: float = 0.0,
        idle: float = 0.0,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None: ...
    def progress(self) -> None: ...
    def rearm(self) -> None: ...
    def gap_passed(self) -> bool: ...

class ClientProtocol(asyncio.Protocol):
    """One HTTP/1.1 client connection: write a request, parse its response."""

    transport: Any
    idle_close_after: float
    on_lost: Any
    pool_key: Any
    deadline: Deadline | None
    pooled: bool
    unread: bool
    closed: bool
    status_code: int
    http_version: str | None
    headers: Headers | None
    failure: str | None
    buffered: int
    def __init__(
        self, loop: asyncio.AbstractEventLoop, *, max_header_bytes: int = ...
    ) -> None: ...
    def send_request(
        self,
        method: bytes,
        target: bytes,
        authority: bytes,
        headers: Headers,
        body: bytes | None = None,
        chunked: bool = False,
        head: bool = False,
        host_as_header: bool = False,
        absolute: bool = False,
    ) -> None: ...
    def send_chunk(self, data: bytes) -> None: ...
    def end_chunks(self) -> None: ...
    def drain_waiter(self) -> asyncio.Future[None] | None: ...
    def wait(self) -> asyncio.Future[None]: ...
    def read(self) -> bytes | None: ...
    def close(self) -> None: ...
    @property
    def head_ready(self) -> bool: ...
    @property
    def done(self) -> bool: ...
    @property
    def reusable(self) -> bool: ...
    @property
    def received(self) -> bool: ...
    def no_reuse(self) -> None: ...
