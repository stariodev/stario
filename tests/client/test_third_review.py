"""Defects found by the third review of the client (5.10.0 release, December 2026).

Each test failed on the reviewed commit (dce4dba).
"""

from __future__ import annotations

import pytest

from stario.http.client import ProtocolError, Request
from stario.http.client._models import Response
from stario.http.headers import Headers

# -- repr --------------------------------------------------------------------


def test_repr_hides_the_query_as_error_messages_do() -> None:
    request = Request("GET", "https://user:pw@api.example.com/v1/items?key=secret#top")
    response = Response(200, Headers(), request=request)
    for text in (repr(request), repr(response)):
        assert "secret" not in text
        assert "pw" not in text
        assert "top" not in text
        assert "api.example.com/v1/items" in text
    assert repr(response) == "<Response [200] https://***@api.example.com/v1/items>"


# -- iter_lines ----------------------------------------------------------------


class _Pieces:
    """A body that hands out fixed raw pieces; records how it ended."""

    def __init__(self, pieces: list[bytes]) -> None:
        self.pieces = list(pieces)
        self.ended: str | None = None

    async def next_chunk(
        self, deadline: float | None, idle: float | None
    ) -> bytes | None:
        return self.pieces.pop(0) if self.pieces else None

    def check_loop(self) -> None:
        return None

    async def finish(self, deadline: float | None) -> None:
        self.ended = "finish"

    async def close(self, deadline: float | None, failed: bool = False) -> None:
        self.ended = "failed" if failed else "close"


def _streamed(*pieces: bytes) -> tuple[Response, _Pieces]:
    body = _Pieces(list(pieces))
    return Response(
        200, Headers(), request=Request("GET", "http://x/"), body=body
    ), body


async def _lines(response: Response, limit: int) -> list[str]:
    return [line async for line in response.iter_lines(max_line_length=limit)]


async def test_iter_lines_bounds_a_line_that_never_ends() -> None:
    """A server that sends 2 MiB with no line feed: 5.10.0 held all of it."""
    response, body = _streamed(*[b"x" * 65536] * 32)
    with pytest.raises(ProtocolError, match="max_line_length"):
        async for _ in response.iter_lines():
            pass
    assert body.ended == "failed"
    assert body.pieces  # it stopped reading at the limit, not at the end


@pytest.mark.parametrize(
    "pieces",
    [
        [b"abc\n0123456789AB\nz\n"],  # the long line inside one piece
        [b"abc\n01234", b"56789AB\nz\n"],  # across two pieces
        [b"abc\n0123456789", b"AB", b"\nz\n"],  # open at the limit, then over
        [b"abc\n0123456789AB"],  # the last, open line
    ],
)
async def test_iter_lines_limit_does_not_depend_on_the_split(
    pieces: list[bytes],
) -> None:
    response, _ = _streamed(*pieces)
    with pytest.raises(ProtocolError, match=r"max_line_length \(10 characters\)"):
        await _lines(response, 10)


async def test_iter_lines_at_the_limit_passes() -> None:
    response, _ = _streamed(b"0123456789\n01234", b"56789\r\n", b"ab")
    assert await _lines(response, 10) == ["0123456789", "0123456789", "ab"]
    with pytest.raises(ValueError, match="max_line_length"):
        await _lines(_streamed(b"a")[0], 0)


async def test_iter_lines_counts_the_line_without_its_cr() -> None:
    response, _ = _streamed(b"0123456789", b"\r", b"\n", b"0123456789A\r\n")
    with pytest.raises(ProtocolError):
        await _lines(response, 10)
    response, _ = _streamed(b"0123456789", b"\r", b"\n", b"0123456789\r\n")
    assert await _lines(response, 10) == ["0123456789", "0123456789"]
