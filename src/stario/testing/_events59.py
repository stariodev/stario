"""The 5.9 rules of `TestStreamResponse.iter_events`, kept until 6.0.

Stario 5.9's `TestClient` read `text/event-stream` by rules of its own. In
5.10 the WHATWG reader (`stario_cython.client.EventReader`) is the source
of truth, and this module rebuilds the 5.9 output beside it, so a 5.9 test
sees what it saw, and is warned when 6.0 will show something else.

The 5.9 rules:

- an event ends at the first `\\n\\n` or `\\r\\n\\r\\n`; a CR alone ends nothing;
- comments and an event with no data are yielded too, as `{}` or
  `{"event": ...}`;
- `id` is on the event that carries it only;
- every space after the colon is stripped, and spaces around a field name;
- a line that starts with a space continues the last data line;
- keys come in the order their lines came, `data` last.

The 5.9 code was quadratic in places (it searched the whole buffer for
each event and joined continuation lines one at a time). This one reads
each byte a bounded number of times, and an unfinished event holds at most
`HARD_LIMIT` bytes (or `max_event_bytes`, when that is larger).
"""

from __future__ import annotations

from collections import deque

from stario.http.client._errors import ProtocolError
from stario_cython.client import EventReader, EventTooLarge

# What one unfinished event may hold by the 5.9 rules before the response
# ends with ProtocolError. 5.9 had no limit; 6.0 has `max_event_bytes`.
HARD_LIMIT = 64 * 1024 * 1024

DIFFERS = (
    "TestStreamResponse.iter_events() read this stream by the 5.9 rules, and "
    "Stario 6.0 reads it differently. 6.0 follows WHATWG: a comment or an "
    "event with no data is not yielded, id carries over to later events, one "
    "space is stripped after the colon, and keys come as event, data, id. "
    'Pass iter_events(rules="whatwg") to read by the 6.0 rules now.'
)


def too_large(limit: int) -> str:
    return (
        "TestStreamResponse.iter_events() read an event larger than "
        f"max_event_bytes ({limit} bytes). Stario 6.0 raises ProtocolError "
        'here. Pass iter_events(rules="whatwg", max_event_bytes=...) with a '
        "limit that fits."
    )


def parse_event(raw: bytes) -> dict[str, str]:
    """One event by the 5.9 rules (`raw` without its blank line)."""
    text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n")
    data: list[list[str]] = []  # each data line, as its continuation pieces
    event: dict[str, str] = {}
    for line in text.split("\n"):
        if not line or line[0] == ":":
            continue
        if line[0] == " ":
            if data:
                data[-1].append(line[1:])
            continue
        name, colon, rest = line.partition(":")
        if colon:
            rest = rest.lstrip(" ")
        else:
            name, rest = line, ""
        name = name.strip()
        if name == "data":
            data.append([rest])
        elif name in ("event", "id"):
            event[name] = rest
    if data:
        event["data"] = "\n".join("".join(pieces) for pieces in data)
    return event


class Events59:
    """The 5.9 splitter: `feed` bytes, `next` an event or None."""

    __slots__ = ("_buf", "_limit", "_scan", "_start")

    def __init__(self, limit: int = HARD_LIMIT) -> None:
        self._buf = bytearray()
        self._start = 0  # the first byte not handed out
        self._scan = 0  # no separator starts before this byte
        self._limit = limit

    def feed(self, data: bytes) -> None:
        if self._start:
            del self._buf[: self._start]
            self._scan = max(self._scan - self._start, 0)
            self._start = 0
        self._buf += data

    def next(self) -> dict[str, str] | None:
        buf, start = self._buf, self._start
        begin = max(start, self._scan)
        lf = buf.find(b"\n\n", begin)
        # A `\r\n\r\n` counts only when it starts before that `\n\n`.
        crlf = buf.find(b"\r\n\r\n", begin, len(buf) if lf < 0 else lf + 3)
        if crlf >= 0:
            end, after = crlf, crlf + 4
        elif lf >= 0:
            end, after = lf, lf + 2
        else:
            self._scan = max(len(buf) - 3, start)
            if len(buf) - start > self._limit:
                raise ProtocolError(
                    f"A server-sent event is larger than {self._limit} bytes; "
                    "the response was ended.",
                    help_text='Read it with iter_events(rules="whatwg", '
                    "max_event_bytes=...).",
                )
            return None
        raw = bytes(buf[start:end])
        self._start = self._scan = after
        return parse_event(raw)


class CompatEvents:
    """The 5.9 output, and whether 6.0 (WHATWG) gives the same for the stream.

    Both readers get the same bytes. Each 5.9 event is matched with the next
    WHATWG event, keys and their order included; the first mismatch, a 5.9
    event with no WHATWG event, or WHATWG events left at the end, is a
    difference. After one, the WHATWG reader is dropped and `warnings`
    holds the one message to show. An event over `max_event_bytes` is a
    warning too (6.0 raises there), not an error.
    """

    __slots__ = ("_new", "_old", "_whatwg", "complete", "limit", "warnings")

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.complete = False  # the whole body was fed (it was read already)
        self._old = Events59(max(HARD_LIMIT, limit))
        self._new: EventReader | None = EventReader(limit)
        self._whatwg: deque[dict[str, str]] = deque()
        self.warnings: list[str] = []

    def feed(self, data: bytes) -> None:
        self._old.feed(data)
        new = self._new
        if new is None:
            return
        new.feed(data)
        try:
            while (event := new.next()) is not None:
                self._whatwg.append(event)
        except EventTooLarge:
            self._stop(too_large(self.limit))

    def next(self) -> dict[str, str] | None:
        event = self._old.next()
        if event is not None and self._new is not None:
            whatwg = self._whatwg.popleft() if self._whatwg else None
            if whatwg is None or list(whatwg.items()) != list(event.items()):
                self._stop(DIFFERS)
        return event

    def end(self) -> None:
        """The body ended: WHATWG events left over are a difference."""
        if self._new is not None and self._whatwg:
            self._stop(DIFFERS)
        self._new = None

    def _stop(self, message: str) -> None:
        self._new = None
        self._whatwg.clear()
        self.warnings.append(message)
