"""`stario_cython.client.ClientProtocol` fed bytes directly: the writer and the parser."""

from __future__ import annotations

import asyncio

import pytest

from stario.http.headers import Headers
from stario_cython.client import ClientProtocol


class Sink(asyncio.Transport):
    """A transport that keeps what the protocol writes."""

    def __init__(self) -> None:
        super().__init__()
        self.written: list[bytes] = []
        self.closed = False

    def write(self, data) -> None:
        self.written.append(bytes(data))

    def close(self) -> None:
        self.closed = True

    def is_closing(self) -> bool:
        return self.closed

    @property
    def wire(self) -> bytes:
        return b"".join(self.written)


def connect(*, max_header_bytes: int | None = None) -> tuple[ClientProtocol, Sink]:
    loop = asyncio.get_running_loop()
    if max_header_bytes is None:
        protocol = ClientProtocol(loop)
    else:
        protocol = ClientProtocol(loop, max_header_bytes=max_header_bytes)
    sink = Sink()
    protocol.connection_made(sink)
    return protocol, sink


def get(
    protocol: ClientProtocol, *, method: bytes = b"GET", head: bool = False
) -> None:
    protocol.send_request(method, b"/x", b"example.com", Headers(), None, False, head)


def body_of(protocol: ClientProtocol) -> bytes:
    parts = []
    while (chunk := protocol.read()) is not None:
        parts.append(chunk)
    return b"".join(parts)


# -- the writer ------------------------------------------------------------


async def test_request_head_host_from_authority_then_headers() -> None:
    protocol, sink = connect()
    headers = Headers()
    headers.set("accept", "*/*")
    protocol.send_request(b"POST", b"/a?b=1", b"example.com:8080", headers, b"hi")
    assert sink.wire == (
        b"POST /a?b=1 HTTP/1.1\r\nhost: example.com:8080\r\naccept: */*\r\n"
        b"content-length: 2\r\n\r\nhi"
    )


async def test_a_large_body_goes_out_after_the_head() -> None:
    protocol, sink = connect()
    body = b"x" * 100_000
    protocol.send_request(b"PUT", b"/", b"h", Headers(), body)
    assert sink.written[1] is body
    assert sink.written[0].endswith(b"content-length: 100000\r\n\r\n")


async def test_chunked_body_framing() -> None:
    protocol, sink = connect()
    protocol.send_request(b"POST", b"/", b"h", Headers(), None, True)
    protocol.send_chunk(b"abc")
    protocol.send_chunk(b"")  # an empty chunk would end the body: skipped
    protocol.send_chunk(b"0123456789abcdef!")
    protocol.end_chunks()
    head, _, body = sink.wire.partition(b"\r\n\r\n")
    assert b"transfer-encoding: chunked" in head
    assert b"content-length" not in head
    assert body == b"3\r\nabc\r\n11\r\n0123456789abcdef!\r\n0\r\n\r\n"


@pytest.mark.parametrize(
    ("name", "value"),
    [
        (b"x-a", b"one\r\nx-injected: 1"),
        (b"x-a", b"one\ntwo"),
        (b"x-a", b"one\x00"),
        (b"x-a", b"one\x7f"),
        (b"x-a", b"\x01"),
        (b"x a", b"1"),
        (b"x-a\r\nx-b", b"1"),
        (b"x:a", b"1"),
    ],
)
async def test_control_characters_in_headers_are_refused(
    name: bytes, value: bytes
) -> None:
    protocol, sink = connect()
    headers = Headers()
    headers.unsafe_add(name, value)  # skips Headers' own checks, as middleware could
    with pytest.raises(ValueError, match="Invalid"):
        protocol.send_request(b"GET", b"/", b"h", headers)
    assert sink.written == []


@pytest.mark.parametrize("name", [b"host", b"content-length", b"transfer-encoding"])
async def test_framing_headers_cannot_be_set_by_hand(name: bytes) -> None:
    protocol, sink = connect()
    headers = Headers()
    headers.unsafe_add(name, b"1")
    with pytest.raises(ValueError, match="yourself"):
        protocol.send_request(b"POST", b"/", b"h", headers, b"x")
    assert sink.written == []


@pytest.mark.parametrize(
    ("method", "target", "authority"),
    [
        (b"GE T", b"/", b"h"),
        (b"GET\r\n", b"/", b"h"),
        (b"", b"/", b"h"),
        (b"GET", b"/a b", b"h"),
        (b"GET", b"/a\x00", b"h"),
        (b"GET", b"/a\r\nx: 1", b"h"),
        (b"GET", b"/\xc3\xa9", b"h"),
        (b"GET", b"http://evil/", b"h"),
        (b"GET", b"", b"h"),
        (b"GET", b"/", b"h\r\nx: 1"),
        (b"GET", b"/", b"evil.com/path"),
        (b"GET", b"/", b"user@h"),
        (b"GET", b"/", b""),
    ],
)
async def test_bad_method_target_or_host_is_refused(
    method: bytes, target: bytes, authority: bytes
) -> None:
    protocol, sink = connect()
    with pytest.raises(ValueError, match="Invalid"):
        protocol.send_request(method, target, authority, Headers())
    assert sink.written == []


async def test_no_second_request_while_a_response_is_due() -> None:
    protocol, sink = connect()
    get(protocol)
    with pytest.raises(RuntimeError, match="response is still due"):
        get(protocol)
    protocol.data_received(b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\n\r\nok")
    assert not protocol.reusable  # body bytes not taken yet
    assert body_of(protocol) == b"ok"
    assert protocol.reusable
    get(protocol)  # read to the end: the connection takes the next one
    assert sink.wire.count(b"GET /x") == 2
    assert protocol.status_code == 0
    assert not protocol.head_ready


async def test_a_response_not_read_to_the_end_is_not_reusable() -> None:
    protocol, _ = connect()
    get(protocol)
    protocol.data_received(b"HTTP/1.1 200 OK\r\ncontent-length: 4\r\n\r\nab")
    assert not protocol.reusable


@pytest.mark.parametrize(
    "head",
    [
        b"HTTP/1.1 200 OK\r\nconnection: close\r\ncontent-length: 0\r\n\r\n",
        b"HTTP/1.0 200 OK\r\ncontent-length: 0\r\n\r\n",
    ],
)
async def test_connection_close_or_http10_is_not_reusable(head: bytes) -> None:
    protocol, _ = connect()
    get(protocol)
    protocol.data_received(head)
    assert protocol.done
    assert not protocol.reusable


async def test_bytes_after_the_response_spend_the_connection() -> None:
    protocol, _ = connect()
    get(protocol)
    protocol.data_received(
        b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\n\r\nokHTTP/1.1 200 OK\r\n\r\n"
    )
    assert protocol.done
    assert protocol.failure is None
    assert body_of(protocol) == b"ok"
    assert not protocol.reusable


# -- the parser ------------------------------------------------------------


async def test_length_body_in_pieces() -> None:
    protocol, _ = connect()
    get(protocol)
    protocol.data_received(
        b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\nX-A:  b \r\n\r\nhe"
    )
    assert protocol.head_ready
    assert not protocol.done
    assert protocol.status_code == 200
    assert protocol.http_version == "HTTP/1.1"
    assert protocol.headers is not None
    assert protocol.headers.items() == [("content-length", "5"), ("x-a", "b")]
    protocol.data_received(b"llo")
    assert protocol.done
    assert body_of(protocol) == b"hello"


async def test_chunked_body_and_trailers_are_dropped() -> None:
    protocol, _ = connect()
    get(protocol)
    protocol.data_received(
        b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\n"
        b"3;ext=1\r\nabc\r\n2\r\nde\r\n0\r\nx-trailer: 1\r\n\r\n"
    )
    assert protocol.done
    assert body_of(protocol) == b"abcde"
    assert protocol.headers is not None
    assert "x-trailer" not in protocol.headers


@pytest.mark.parametrize(
    "response",
    [
        # Content-Length and Transfer-Encoding together.
        b"HTTP/1.1 200 OK\r\ncontent-length: 3\r\ntransfer-encoding: chunked\r\n\r\n",
        b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\ncontent-length: 3\r\n\r\n",
        # Two different Content-Length values (and two equal ones).
        b"HTTP/1.1 200 OK\r\ncontent-length: 3\r\ncontent-length: 4\r\n\r\nabcd",
        b"HTTP/1.1 200 OK\r\ncontent-length: 3\r\ncontent-length: 3\r\n\r\nabc",
        b"HTTP/1.1 200 OK\r\ncontent-length: 3, 4\r\n\r\nabcd",
        # Malformed chunk sizes.
        b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\nzz\r\nab\r\n",
        b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\n-1\r\n",
        b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\nffffffffffffffffff\r\n",
        b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\n3\r\nabcX\r\n",
        # Garbage instead of a status line, and a bad header line.
        b"HTTP/1.1 2OO OK\r\n\r\n",
        b"NOTHTTP\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nbad header\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nx-a: 1\r\n folded\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nx-a: a\x00b\r\n\r\n",
    ],
)
async def test_smuggling_shapes_fail_the_connection(response: bytes) -> None:
    protocol, sink = connect()
    get(protocol)
    protocol.data_received(response)
    assert protocol.failure is not None
    assert sink.closed
    assert not protocol.done
    assert not protocol.reusable


async def test_a_head_larger_than_max_header_bytes_fails() -> None:
    protocol, sink = connect(max_header_bytes=1024)
    get(protocol)
    protocol.data_received(b"HTTP/1.1 200 OK\r\n")
    for i in range(40):
        protocol.data_received(b"x-%d: %s\r\n" % (i, b"v" * 30))
    assert protocol.failure is not None
    assert "max_header_bytes" in protocol.failure
    assert sink.closed
    assert not protocol.head_ready


async def test_101_fails_as_no_upgrade_was_asked_for() -> None:
    protocol, sink = connect()
    get(protocol)
    protocol.data_received(
        b"HTTP/1.1 101 Switching Protocols\r\nupgrade: websocket\r\n"
        b"connection: upgrade\r\n\r\n"
    )
    assert protocol.failure is not None
    assert "101" in protocol.failure
    assert sink.closed


async def test_1xx_are_skipped() -> None:
    protocol, _ = connect()
    get(protocol)
    protocol.data_received(
        b"HTTP/1.1 100 Continue\r\n\r\n"
        b"HTTP/1.1 103 Early Hints\r\nlink: </a.css>\r\n\r\n"
        b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\n\r\nok"
    )
    assert protocol.status_code == 200
    assert protocol.headers is not None
    assert protocol.headers.items() == [("content-length", "2")]
    assert body_of(protocol) == b"ok"


async def test_head_has_no_body_whatever_the_headers_say() -> None:
    protocol, _ = connect()
    get(protocol, method=b"HEAD", head=True)
    protocol.data_received(b"HTTP/1.1 200 OK\r\ncontent-length: 99\r\n\r\n")
    assert protocol.done
    assert protocol.reusable
    assert body_of(protocol) == b""


@pytest.mark.parametrize("status", [204, 304])
async def test_204_and_304_have_no_body(status: int) -> None:
    protocol, _ = connect()
    get(protocol)
    protocol.data_received(b"HTTP/1.1 %d X\r\ncontent-length: 5\r\n\r\n" % status)
    assert protocol.done
    assert body_of(protocol) == b""


async def test_a_short_body_fails_when_the_connection_closes() -> None:
    protocol, _ = connect()
    get(protocol)
    protocol.data_received(b"HTTP/1.1 200 OK\r\ncontent-length: 10\r\n\r\nabc")
    protocol.connection_lost(None)
    assert not protocol.done
    assert protocol.failure is not None
    assert "middle" in protocol.failure


async def test_a_close_mid_chunk_fails() -> None:
    protocol, _ = connect()
    get(protocol)
    protocol.data_received(
        b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\n5\r\nab"
    )
    protocol.eof_received()
    assert not protocol.done
    assert protocol.failure is not None


async def test_a_close_before_the_head_fails() -> None:
    protocol, _ = connect()
    get(protocol)
    protocol.data_received(b"HTTP/1.1 200 OK\r\ncontent-")
    protocol.connection_lost(None)
    assert protocol.failure is not None
    assert "head" in protocol.failure


async def test_a_body_without_framing_ends_at_close() -> None:
    protocol, _ = connect()
    get(protocol)
    protocol.data_received(b"HTTP/1.1 200 OK\r\n\r\nall of ")
    protocol.data_received(b"it")
    assert not protocol.done
    protocol.connection_lost(None)
    assert protocol.done
    assert protocol.failure is None
    assert body_of(protocol) == b"all of it"
    assert not protocol.reusable


async def test_a_waiter_wakes_on_progress() -> None:
    protocol, _ = connect()
    get(protocol)
    waiter = protocol.wait()
    assert protocol.wait() is waiter
    asyncio.get_running_loop().call_soon(
        protocol.data_received, b"HTTP/1.1 200 OK\r\ncontent-length: 0\r\n\r\n"
    )
    await asyncio.wait_for(waiter, 1)
    assert protocol.done
