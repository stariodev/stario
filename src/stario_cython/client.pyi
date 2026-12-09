import asyncio
from abc import ABCMeta
from typing import Any

from stario.http.headers import Headers

DEFAULT_MAX_HEADER_BYTES: int
FIRED_NONE: int
FIRED_EXCHANGE: int
FIRED_IDLE: int
FIRED_CONNECT: int
FIRED_UNREAD: int

FREE_THREADED: bool

def h2_error_name(code: int) -> str: ...
def freeze[T](obj: T) -> T: ...
def freeze_code(namespace: dict[str, Any]) -> int: ...
def freeze_owned[T](obj: T) -> T: ...
def new_shared[T](cls: type[T], *args: Any, **kwargs: Any) -> T: ...
def plain_url(url: str) -> str | None: ...
def untouched_bytearray(size: int) -> bytearray: ...
def split_plain(url: str) -> tuple[str, str, int, bytes, bytes] | None: ...

class Shared(ABCMeta):
    """Metaclass: an instance with `_shared` true becomes immortal (free-threaded builds)."""

class Deadline:
    """One request's deadlines, compared by the loop's tick."""

    at: float
    connect_at: float
    idle: float
    task: asyncio.Task[Any] | None
    fired: int
    on_expire: Any
    idle_on: bool
    unread_after: float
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

    @property
    def loop(self) -> asyncio.AbstractEventLoop: ...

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

class H2Stream:
    """One request on an `H2Connection`: its response, as `ClientProtocol` reads one."""

    connection: H2Connection
    stream_id: int
    status_code: int
    headers: Headers | None
    failure: str | None
    closed: bool
    done: bool
    retry: bool
    received: bool
    reset_sent: bool
    buffered: int
    error_code: int
    send_pending: int
    deadline: Deadline | None
    @property
    def http_version(self) -> str: ...
    @property
    def head_ready(self) -> bool: ...
    def send(self, data: bytes) -> None: ...
    def end_body(self) -> None: ...
    def drain_waiter(self) -> asyncio.Future[None] | None: ...
    def wait(self) -> asyncio.Future[None]: ...
    def read(self) -> bytes | None: ...
    def reset(self) -> None: ...

class H2Connection(asyncio.Protocol):
    """One HTTP/2 client connection: many `H2Stream` requests at once."""

    @property
    def loop(self) -> asyncio.AbstractEventLoop: ...

    transport: Any
    closed: bool
    failure: str | None
    goaway: bool
    goaway_last_id: int
    goaway_code: int
    goaway_debug: bytes
    settings_received: bool
    ping_after: float
    ping_timeout: float
    idle_close_after: float
    settings_timeout: float
    connect_failed: bool
    buffered: int
    streams_opened: int
    pings_sent: int
    pushes_refused: int
    on_lost: Any
    on_change: Any
    pool_key: Any
    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        *,
        max_header_bytes: int = ...,
        ping_after: float = 0.0,
        ping_timeout: float = 0.0,
        idle_close_after: float = 0.0,
        settings_timeout: float = 0.0,
    ) -> None: ...
    @property
    def remote_max_streams(self) -> int: ...
    @property
    def active(self) -> int: ...
    @property
    def can_take(self) -> bool: ...
    @property
    def usable(self) -> bool: ...
    def no_reuse(self) -> None: ...
    def submit(
        self,
        method: bytes,
        scheme: bytes,
        authority: bytes,
        path: bytes,
        headers: Headers,
        body: bytes | None = None,
        streaming: bool = False,
        authority_as_header: bool = False,
    ) -> H2Stream: ...
    def close(self) -> None: ...
    def abort(self, why: str | None = None) -> None: ...

DEFAULT_MAX_EVENT_BYTES: int

class EventTooLarge(ValueError): ...

class EventReader:
    """Server-sent events from body pieces: `feed` bytes, `next` an event or None."""

    limit: int
    def __init__(self, limit: int = ...) -> None: ...
    def feed(self, data: bytes | bytearray | memoryview) -> None: ...
    def next(self) -> dict[str, str] | None: ...
    @property
    def buffered(self) -> int: ...
    @property
    def last_event_id(self) -> str: ...
