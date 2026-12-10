"""A transport that answers with fixed bytes, over the real client protocol."""

from __future__ import annotations

import asyncio
from typing import Any

from stario.http.client._h1 import H1Body, send_chunks, start_request
from stario.http.client._models import Request, Response
from stario_cython.client import ClientProtocol


class _Socket(asyncio.Transport):
    def __init__(self, protocol: ClientProtocol, answer: bytes, close: bool) -> None:
        super().__init__()
        self.protocol = protocol
        self.answer = answer
        self.close_after = close
        self.received = bytearray()
        self.closing = False
        self.answered = False

    def write(self, data: Any) -> None:
        self.received += bytes(data)
        if not self.answered:
            self.answered = True
            asyncio.get_running_loop().call_soon(self._answer)

    def _answer(self) -> None:
        if self.closing:
            return
        self.protocol.data_received(self.answer)
        if self.close_after:
            self.close()

    def close(self) -> None:
        if not self.closing:
            self.closing = True
            asyncio.get_running_loop().call_soon(self.protocol.connection_lost, None)

    def is_closing(self) -> bool:
        return self.closing


class Canned:
    """Answers each request with the next of `answers` (raw HTTP/1.1 bytes).

    `close=True` closes the connection after the bytes, as a server that
    ends a close-delimited (or broken) response would. `sent` keeps the
    request bytes each connection received.
    """

    def __init__(self, *answers: bytes, close: bool = False) -> None:
        self.answers = list(answers)
        self.close = close
        self.sockets: list[_Socket] = []

    @property
    def sent(self) -> list[bytes]:
        return [bytes(s.received) for s in self.sockets]

    async def __call__(self, request: Request) -> Response:
        protocol = ClientProtocol(asyncio.get_running_loop())
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        socket = _Socket(protocol, answer, self.close)
        self.sockets.append(socket)
        protocol.connection_made(socket)
        body = H1Body(protocol)
        try:
            stream = start_request(protocol, request)
            if stream is not None:
                await send_chunks(
                    protocol, stream, request.deadline, request.stall_timeout
                )
            await body.head(request.deadline, request.stall_timeout)
        except BaseException:
            await body.close(request.deadline)
            raise
        assert protocol.headers is not None
        return Response(
            protocol.status_code,
            protocol.headers,
            request=request,
            http_version=protocol.http_version or "HTTP/1.1",
            body=body,
        )
