"""Datastar Server-Sent Events bound to one response writer.

`SSE(w)` holds nothing but `w`, so build it wherever you need it:
`SSE(w).patch_signals(...)` in one branch and `sse = SSE(w)` in another both
work. The stream opens when the first event is written. A long-lived stream
calls `sse.open()` first, so the headers go out before the first wait.

A Datastar request is answered with SSE events (or `w.empty()`, a 204).
Datastar ignores every other status, so a 404 or a redirect never reaches
the user: send `patch_elements`, `patch_signals` or `navigate` instead.
"""

from collections.abc import Mapping
from typing import Any, Literal

from stario.exceptions import StarioError, StarioRuntime
from stario.http.redirect import normalized_location
from stario.http.writer import Writer
from stario.json import JsonValue
from stario.json import dumps as json_dumps
from stario.json import dumps_bytes as json_dumps_bytes
from stario.markup.render import render_bytes
from stario_cython.markup import check_raw_text

from .format import (
    Duration,
    SignalValue,
    _expand_for_encode,
    duration_ms,
    encode_signals,
    require_mapping,
)

type JsonObject = Mapping[str, JsonValue]
type PatchMode = Literal[
    "outer", "inner", "replace", "prepend", "append", "before", "after"
]
type Namespace = Literal["svg", "mathml"]

_PATCH_MODE_LINES: dict[str, bytes] = {
    "outer": b"data: mode outer",
    "inner": b"data: mode inner",
    "replace": b"data: mode replace",
    "prepend": b"data: mode prepend",
    "append": b"data: mode append",
    "before": b"data: mode before",
    "after": b"data: mode after",
}
_PATCH_MODE_HELP = "Use one of: " + ", ".join(_PATCH_MODE_LINES) + "."
_NAMESPACE_LINES: dict[str, bytes] = {
    "svg": b"data: namespace svg",
    "mathml": b"data: namespace mathml",
}
_EVENT_PATCH_ELEMENTS = b"event: datastar-patch-elements"
_EVENT_PATCH_SIGNALS = b"event: datastar-patch-signals"
# Datastar SDK default; `retry="1s"` means "do not emit the field".
_SSE_RETRY_DEFAULT = 1000


def _sse_field_value(name: str, value: str) -> bytes:
    """Encode one logical SSE field value; payload newlines are handled elsewhere."""
    if "\r" in value or "\n" in value:
        raise StarioError(
            "Datastar SSE field values must not contain line breaks",
            context={"field": name, "value": value[:100]},
            help_text=(
                "Only event payloads may be multiline. Keep selector and option "
                "values on one line."
            ),
        )
    return value.encode()


def _sse_payload_lines(data: bytes) -> list[bytes]:
    """Split an SSE payload on CR, LF, or CRLF (HTML event-stream line endings).

    Rendered markup and compact JSON carry no line breaks, so the common
    case is one `data:` line and no copies of the payload.
    """
    # Byte values, not b"\n": `int in bytes` is one memchr, while a bytes
    # needle goes through the buffer protocol (several times slower).
    if 10 not in data and 13 not in data:  # LF, CR
        return [data]
    return data.replace(b"\r\n", b"\n").replace(b"\r", b"\n").split(b"\n")


def _html_bytes(content: Any) -> bytes:
    """`patch_elements` content as bytes: finished HTML as is, markup rendered."""
    if isinstance(content, bytes):
        return content
    if isinstance(content, str):
        raise StarioError(
            "patch_elements() does not accept a plain str",
            help_text=(
                "Pass markup built with h.*, bytes, or wrap finished HTML "
                "in SafeString(...)."
            ),
        )
    return render_bytes(content)


def _sse_event_meta(event_id: str | None, retry: Duration | None) -> list[bytes]:
    """`id:`/`retry:` fields placed right after the `event:` line."""
    lines: list[bytes] = []
    if event_id is not None:
        if "\x00" in event_id:
            raise StarioError(
                "Datastar SSE event_id must not contain NUL",
                context={"event_id": event_id[:100]},
            )
        lines.append(b"id: " + _sse_field_value("event_id", event_id))
    if retry is not None:
        ms = duration_ms(retry, "retry")
        if ms <= 0:  # the client would reconnect in a tight loop
            raise StarioError(
                "Datastar SSE retry must be longer than 0",
                context={"retry": repr(retry)},
                help_text="The time the client waits before it reconnects, e.g. '3s'.",
            )
        if ms != _SSE_RETRY_DEFAULT:
            lines.append(f"retry: {ms}".encode("ascii"))
    return lines


class SSE:
    """Datastar SSE response bound to one `Writer`.

    `open()` sends headers immediately. If you skip it, the first event opens the
    stream. `retry=` on an event is a duration (`"3s"`): how long the client
    waits before it reconnects. Event bytes still go through `Writer.write()`,
    so normal streaming compression policy applies. `patch_signals()` keys pass through to Datastar
    unchanged; names starting with `_` are local signals the browser does not
    send. A dot in a key is a nested path — `{"ui.open": True}` patches
    `$ui.open`.
    """

    __slots__ = ("w",)

    def __init__(self, w: Writer) -> None:
        self.w = w

    def open(self) -> None:
        """Send `text/event-stream` headers now, before the first event."""
        self._prepare_headers()
        if not self.w.started:
            self.w.write_headers(200)

    def patch_elements(
        self,
        content: Any,
        *,
        mode: PatchMode | None = None,
        selector: str | None = None,
        namespace: Namespace | None = None,
        view_transition: bool = False,
        view_transition_selector: str | None = None,
        event_id: str | None = None,
        retry: Duration | None = None,
    ) -> None:
        """Patch DOM elements with Stario markup, a `SafeString`, or `bytes`.

        Markup built with `h.*` is rendered with escaping. A `SafeString` and
        `bytes` are finished HTML and go out as they are. Plain `str` raises
        `StarioError`.
        """
        mode_line = _PATCH_MODE_LINES.get(mode) if mode is not None else None
        if mode is not None and mode_line is None:
            raise StarioError(
                "Unknown Datastar patch mode",
                context={"mode": str(mode)},
                help_text=_PATCH_MODE_HELP,
            )
        ns_line = _NAMESPACE_LINES.get(namespace) if namespace is not None else None
        if namespace is not None and ns_line is None:
            raise StarioError(
                "Unknown Datastar patch namespace",
                context={"namespace": str(namespace)},
                help_text="Use 'svg', 'mathml', or omit namespace.",
            )

        if (
            mode_line is None
            and not selector
            and ns_line is None
            and not view_transition
            and view_transition_selector is None
            and event_id is None
            and retry is None
        ):
            # The common event: no options, so nothing else to check.
            html_bytes = _html_bytes(content)
            if 10 not in html_bytes and 13 not in html_bytes:  # LF, CR
                # One data line: the same bytes as the general path,
                # without building the line list.
                self._prepare_headers()
                self.w.write(
                    b"".join(
                        (
                            b"event: datastar-patch-elements\ndata: elements ",
                            html_bytes,
                            b"\n\n",
                        )
                    )
                )
                return
            lines = [_EVENT_PATCH_ELEMENTS]
        else:
            lines = [_EVENT_PATCH_ELEMENTS, *_sse_event_meta(event_id, retry)]
            if mode_line is not None:
                lines.append(mode_line)
            if selector:
                lines.append(
                    b"data: selector " + _sse_field_value("selector", selector)
                )
            if ns_line is not None:
                lines.append(ns_line)
            if view_transition:
                lines.append(b"data: useViewTransition true")
            if view_transition_selector is not None:
                lines.append(
                    b"data: viewTransitionSelector "
                    + _sse_field_value(
                        "viewTransitionSelector", view_transition_selector
                    )
                )
            html_bytes = _html_bytes(content)

        # SSE represents multiline payloads as repeated `data:` lines.
        # Split on CR, LF, and CRLF: a bare CR is a line terminator in the
        # event-stream parser and must not remain inside a `data:` field.
        for line in _sse_payload_lines(html_bytes):
            lines.append(b"data: elements " + line)

        self._prepare_headers()
        self.w.write(b"\n".join(lines) + b"\n\n")

    def patch_signals(
        self,
        payload: Mapping[str, SignalValue],
        *,
        only_if_missing: bool = False,
        event_id: str | None = None,
        retry: Duration | None = None,
    ) -> None:
        """Patch Datastar signals from a JSON-shaped mapping.

        Dotted keys expand to nested objects, so `{"ui.open": True}`
        patches `$ui.open`. Values may be any Mapping or Sequence (a
        `list[str]` variable, a tuple), sent as JSON objects and arrays.
        """
        data = _expand_for_encode(require_mapping("patch_signals", payload))
        json_bytes = encode_signals(json_dumps_bytes, data)
        if (
            not only_if_missing
            and event_id is None
            and retry is None
            and 10 not in json_bytes
            and 13 not in json_bytes
        ):
            # The common event: one data line (see patch_elements).
            self._prepare_headers()
            self.w.write(
                b"".join(
                    (
                        b"event: datastar-patch-signals\ndata: signals ",
                        json_bytes,
                        b"\n\n",
                    )
                )
            )
            return
        lines = [_EVENT_PATCH_SIGNALS, *_sse_event_meta(event_id, retry)]
        if only_if_missing:
            lines.append(b"data: onlyIfMissing true")
        for line in _sse_payload_lines(json_bytes):
            lines.append(b"data: signals " + line)
        self._prepare_headers()
        self.w.write(b"\n".join(lines) + b"\n\n")

    def navigate(
        self,
        url: str,
        *,
        event_id: str | None = None,
        retry: Duration | None = None,
    ) -> None:
        """Navigate the browser from an SSE response; not an HTTP redirect."""
        safe_url = json_dumps(normalized_location(url))
        self.execute_script(
            f"setTimeout(() => window.location = {safe_url});",
            event_id=event_id,
            retry=retry,
        )

    def replace_url(
        self,
        url: str,
        *,
        event_id: str | None = None,
        retry: Duration | None = None,
    ) -> None:
        """Set the address bar to `url` without a reload or a history entry.

        Keep the URL in step with the view a command just sent, for
        example a filter or a search:

        ```python
        sse.patch_elements(results(view))
        sse.replace_url(HOME.href(query=view.query()))
        ```

        `url` is escaped like `navigate`. The page does not reload.
        """
        # normalized_location refuses line breaks and odd schemes, as for a
        # redirect; json_dumps makes the URL one JavaScript string. Passing
        # history.state keeps the entry's state, so Back still works.
        safe_url = json_dumps(normalized_location(url))
        self.execute_script(
            f"history.replaceState(history.state, '', {safe_url});",
            event_id=event_id,
            retry=retry,
        )

    def execute_script(
        self,
        code: str,
        *,
        auto_remove: bool = True,
        event_id: str | None = None,
        retry: Duration | None = None,
    ) -> None:
        """Run trusted developer-authored JavaScript by appending a script element.

        The code is streamed verbatim; do not interpolate untrusted input
        (put values in with `literal()`). Code that holds `</script` or
        `<!--` raises, as in `h.Script`.
        """
        # The same check as h.Script: "</script" in the code would end the
        # element and turn the rest into page markup.
        check_raw_text(code, "script")
        code_bytes = code.encode("utf-8")
        if auto_remove:
            script = b'<script data-effect="el.remove();">' + code_bytes + b"</script>"
        else:
            script = b"<script>" + code_bytes + b"</script>"
        self.patch_elements(
            script,
            mode="append",
            selector="body",
            event_id=event_id,
            retry=retry,
        )

    def remove(
        self,
        selector: str,
        *,
        event_id: str | None = None,
        retry: Duration | None = None,
    ) -> None:
        """Remove nodes matching `selector`."""
        lines = [
            _EVENT_PATCH_ELEMENTS,
            *_sse_event_meta(event_id, retry),
            b"data: mode remove",
            b"data: selector " + _sse_field_value("selector", selector),
        ]
        self._prepare_headers()
        self.w.write(b"\n".join(lines) + b"\n\n")

    def ping(self, comment: str = "") -> None:
        """Write an SSE comment (`: ...`) to keep proxies and clients alive.

        A heartbeat loop looks like:

        ```python
        async with c.alive():
            while True:
                sse.ping()
                await asyncio.sleep(15)
        ```
        """
        self._prepare_headers()
        if not comment:
            self.w.write(b": \n\n")
            return
        self.w.write(b": " + _sse_field_value("comment", comment) + b"\n\n")

    def _prepare_headers(self) -> None:
        w = self.w
        if w.completed:
            raise StarioRuntime(
                "Cannot send SSE events after the response is completed",
                help_text=(
                    "Create and use `SSE(w)` before response helpers like "
                    "`w.html()`, `w.redirect()`, `w.empty()`, or `w.end()`."
                ),
                example=(
                    "from stario.datastar import SSE\n\n"
                    "sse = SSE(w)\n"
                    "sse.patch_elements(view)\n"
                    "sse.patch_signals({'count': 1})"
                ),
            )

        if w.started:
            if getattr(w, "is_sse", False):
                return
            content_type = w.headers.unsafe_get(b"content-type")
            # Runs once after headers start. Fast-path exact match with what we set below.
            if content_type != b"text/event-stream" and (
                content_type is None
                or content_type.lower().find(b"text/event-stream") < 0
            ):
                raise StarioRuntime(
                    "Cannot send Datastar SSE events: response already started without "
                    "Content-Type: text/event-stream",
                    help_text=(
                        "Create `SSE(w)` and send SSE before any other body or "
                        "non-SSE Content-Type."
                    ),
                )
            mark_sse = getattr(w, "mark_sse", None)
            if mark_sse is not None:
                mark_sse()
            return

        w.headers.unsafe_set(b"content-type", b"text/event-stream")
        w.headers.unsafe_set(b"cache-control", b"no-cache")
