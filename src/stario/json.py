"""Process-wide JSON encode and decode for responses, Datastar, telemetry, and tests.

The codec is two callables. `encode` takes a value and returns one valid JSON
value as text or UTF-8 bytes; it raises `TypeError` or `ValueError` for an
unsupported value. `decode` accepts text, bytes, or a byte array and raises
`ValueError` for invalid JSON. `set_codec(encode, decode)` installs the pair —
a library's own functions plug in directly, for example
`set_codec(orjson.dumps, orjson.loads)`. Set it once at startup; the
functions must be safe to call from any thread.
"""

import json as json_module
import sys
from collections.abc import Callable
from typing import Any, cast

type JsonScalar = str | int | float | bool | None
type JsonValue = JsonScalar | list["JsonValue"] | dict[str, "JsonValue"]
type JsonEncode = Callable[[Any], str | bytes]
type JsonDecode = Callable[[str | bytes | bytearray], Any]

# The GIL is off (a free-threaded build that kept it off), read without
# `sysconfig`, which costs a process 0.3 MB. A build that turns the GIL back
# on never turns it off again, so the shared encoder stays safe there.
if not getattr(sys, "_is_gil_enabled", lambda: True)():
    # Free-threaded: one shared encoder would have its refcount written by
    # every thread on every call. An encoder per call scales.
    def _stdlib_encode(value: Any, /) -> str:
        return json_module.dumps(
            value, allow_nan=False, ensure_ascii=False, separators=(",", ":")
        )

else:
    # One shared encoder: `json.dumps` with these options builds a
    # JSONEncoder on every call, and `encode()` keeps no state between calls.
    _STDLIB_ENCODER = json_module.JSONEncoder(
        allow_nan=False, ensure_ascii=False, separators=(",", ":")
    )
    _stdlib_encode = _STDLIB_ENCODER.encode


_encode: JsonEncode = _stdlib_encode
_decode: JsonDecode = json_module.loads


def set_codec(encode: JsonEncode, decode: JsonDecode, /) -> None:
    """Replace the codec used by later JSON operations.

    Pass the library's own functions: `set_codec(orjson.dumps, orjson.loads)`.
    The encode callable may return text or bytes; Stario converts once where it
    needs the other form. The assignment is not synchronized with active work:
    values already serialized and operations already using the previous codec
    do not change.
    """
    global _encode, _decode
    if not callable(encode) or not callable(decode):
        raise TypeError("set_codec(encode, decode) takes two callables")
    _encode = encode
    _decode = decode


def dumps(value: object, /) -> str:
    """Serialize a value as compact JSON text."""
    out = _encode(value)
    return out if type(out) is str else cast(bytes, out).decode()


def dumps_bytes(value: object, /) -> bytes:
    """Serialize a value as compact UTF-8 JSON bytes."""
    out = _encode(value)
    return out if type(out) is bytes else cast(str, out).encode()


def dumps_script(value: object, /) -> str:
    """JSON text that is safe inside a `<script>` element.

    `<`, `>` and `&` become `\\u003c`, `\\u003e` and `\\u0026`, and U+2028
    and U+2029 are escaped too. The result is still valid JSON and valid
    JavaScript, and user data in it can never end the script:

    ```python
    h.Script({"type": "application/json", "id": "state"}, dumps_script(state))
    h.Script(f"const state = {dumps_script(state)};")
    ```

    `h.Script(dumps(value))` raises instead when the data holds `</script`.
    """
    text = dumps(value)
    # Most JSON has none of these: five C scans instead of five copies.
    # `<` covers "</script" and "<!--"; `>` and `&` close the HTML-comment
    # and entity cases; U+2028/U+2029 end a string literal in older engines.
    if (
        "<" in text
        or ">" in text
        or "&" in text
        or "\u2028" in text
        or "\u2029" in text
    ):
        text = (
            text.replace("<", "\\u003c")
            .replace(">", "\\u003e")
            .replace("&", "\\u0026")
            .replace("\u2028", "\\u2028")
            .replace("\u2029", "\\u2029")
        )
    return text


def loads(data: str | bytes | bytearray, /) -> object:
    """Parse JSON text, bytes, or a byte array into Python values."""
    return _decode(data)


__all__ = [
    "JsonDecode",
    "JsonEncode",
    "JsonScalar",
    "JsonValue",
    "dumps",
    "dumps_bytes",
    "dumps_script",
    "loads",
    "set_codec",
]
