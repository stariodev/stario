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
import math
import sys
from collections.abc import Callable
from types import NoneType, UnionType
from typing import (
    TYPE_CHECKING,
    Any,
    Literal,
    Union,
    cast,
    get_args,
    get_origin,
    get_type_hints,
    is_typeddict,
    overload,
)

from stario.exceptions import RequestBodyError

if TYPE_CHECKING:
    from stario.http.request import Request

type JsonScalar = str | int | float | bool | None
type JsonValue = JsonScalar | list[JsonValue] | dict[str, JsonValue]
type JsonEncode = Callable[[Any], str | bytes]
type JsonDecode = Callable[[str | bytes | bytearray], Any]

# The GIL is off (a free-threaded build that kept it off), read without
# `sysconfig`, which costs a process 0.3 MB. A build that turns the GIL back
# on never turns it off again, so the shared encoder stays safe there.
if not sys._is_gil_enabled():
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


def _reject_constant(constant: str, /) -> Any:
    raise ValueError(f"Invalid JSON constant: {constant}")


def _stdlib_decode(data: str | bytes | bytearray, /) -> Any:
    return json_module.loads(data, parse_constant=_reject_constant)


_STDLIB_CODEC: tuple[JsonEncode, JsonDecode] = (_stdlib_encode, _stdlib_decode)
_codec: tuple[JsonEncode, JsonDecode] = _STDLIB_CODEC


def is_stdlib_codec() -> bool:
    """True while `stario.json` encodes with its standard-library default."""
    return _codec[0] is _stdlib_encode


def set_codec(encode: JsonEncode, decode: JsonDecode, /) -> None:
    """Replace the codec used by later JSON operations.

    Pass the library's own functions: `set_codec(orjson.dumps, orjson.loads)`.
    The encode callable may return text or bytes; Stario converts once where it
    needs the other form. The assignment is atomic as a pair; values already
    serialized and operations already using the previous codec do not change.
    """
    global _codec
    if not callable(encode) or not callable(decode):
        raise TypeError("set_codec(encode, decode) takes two callables")
    _codec = (encode, decode)


def dumps(value: object, /) -> str:
    """Serialize a value as compact JSON text."""
    out = _codec[0](value)
    return out if isinstance(out, str) else out.decode()


def dumps_bytes(value: object, /) -> bytes:
    """Serialize a value as compact UTF-8 JSON bytes."""
    out = _codec[0](value)
    return out if isinstance(out, bytes) else out.encode()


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
    """Parse JSON text, bytes, or a byte array into Python values.

    Follows RFC 8259 by default: `NaN`, `Infinity`, and `-Infinity` raise
    `ValueError`.
    """
    return _codec[1](data)


_SCALARS = (str, int, float, bool, NoneType)
# (required_keys, ((key, allowed_types, allowed_literals), ...))
type _FieldRule = tuple[str, tuple[type, ...], tuple[Any, ...] | None]
type _SchemaRules = tuple[frozenset[str], tuple[_FieldRule, ...]]
_SCHEMA_RULES: dict[type, _SchemaRules] = {}
_SCHEMA_RULES_MAX = 512


def _schema_rules(schema: type) -> _SchemaRules:
    if (rules := _SCHEMA_RULES.get(schema)) is not None:
        return rules
    typed: list[_FieldRule] = []
    for key, hint in get_type_hints(schema).items():
        origin = get_origin(hint)
        members = get_args(hint) if origin in (Union, UnionType) else (hint,)
        allowed_types: set[type] = set()
        allowed_literals: list[Any] = []
        supported = True
        for member in members:
            if member in _SCALARS:
                allowed_types.add(member)
            elif get_origin(member) is Literal:
                lits = get_args(member)
                if not lits or not all(type(v) in _SCALARS for v in lits):
                    supported = False
                    break
                allowed_literals.extend(lits)
            else:
                supported = False
                break
        if not supported:
            continue  # list, nested dict, Any: not checked
        if float in allowed_types:
            allowed_types.add(int)  # JSON `5` is a valid float
        typed.append(
            (
                key,
                tuple(allowed_types),
                tuple(allowed_literals) if allowed_literals else None,
            )
        )
    rules = (cast(frozenset[str], schema.__required_keys__), tuple(typed))
    if len(_SCHEMA_RULES) < _SCHEMA_RULES_MAX:
        _SCHEMA_RULES.setdefault(schema, rules)
    return rules


def check_typeddict_schema(
    data: dict[str, Any],
    schema: type,
    *,
    missing_label: str,
    invalid_label: str,
) -> None:
    """Validate top-level required keys and scalar/Literal fields against a TypedDict."""
    required, typed = _schema_rules(schema)
    if not (required <= data.keys()):
        missing = required - data.keys()
        raise RequestBodyError(
            400, f"Missing {missing_label}: {', '.join(sorted(missing))}"
        )
    for key, allowed_types, allowed_literals in typed:
        if key not in data:
            continue
        val = data[key]
        val_type = type(val)
        ok = val_type in allowed_types
        if ok and val_type is float and not math.isfinite(val):
            ok = False
        if not ok and allowed_literals is not None:
            ok = any(type(lit) is val_type and lit == val for lit in allowed_literals)
        if not ok:
            raise RequestBodyError(400, f"Invalid {invalid_label}: {key}")


def _check_json_content_type(req: Request) -> None:
    raw = req.headers.unsafe_get(b"content-type")
    if not raw:
        return
    media = raw.split(b";", 1)[0].strip().lower()
    if not media or media == b"application/json" or media.endswith(b"+json"):
        return
    raise RequestBodyError(415, "Unsupported Media Type: expected application/json")


@overload
async def read_json(req: Request, *, max_size: int | None = None) -> JsonValue: ...


@overload
async def read_json[T](
    req: Request, schema: type[T], *, max_size: int | None = None
) -> T: ...


async def read_json(
    req: Request, schema: type[Any] | None = None, *, max_size: int | None = None
) -> Any:
    """Read and parse a JSON request body, optionally checking a `TypedDict` schema.

    Raises `RequestBodyError`:
    - `415` when `Content-Type` is present and not JSON (`application/json` or `*+json`);
    - `413` when the body exceeds `max_size` (or `RequestPolicy.max_body_bytes`);
    - `408` when the upload stalls;
    - `400` when the body is empty, invalid JSON, too deeply nested, or does not
      match `schema`.
    """
    if schema is not None and schema not in _SCHEMA_RULES and not is_typeddict(schema):
        raise TypeError(f"read_json() schema must be a TypedDict class, not {schema!r}")
    _check_json_content_type(req)
    raw = await req.body(max_size=max_size)
    if not raw:
        raise RequestBodyError(400, "Empty JSON request body")
    try:
        value = loads(raw)
    except (ValueError, RecursionError) as exc:
        raise RequestBodyError(400, "Invalid JSON request body") from exc
    if schema is not None:
        if not isinstance(value, dict):
            raise RequestBodyError(400, "Expected JSON object")
        check_typeddict_schema(
            cast(dict[str, Any], value),
            schema,
            missing_label="JSON fields",
            invalid_label="JSON field",
        )
    return value


__all__ = [
    "JsonDecode",
    "JsonEncode",
    "JsonScalar",
    "JsonValue",
    "dumps",
    "dumps_bytes",
    "dumps_script",
    "is_stdlib_codec",
    "loads",
    "read_json",
    "set_codec",
]
