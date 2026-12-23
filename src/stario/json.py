"""Process-wide JSON encode and decode for responses, Datastar, telemetry, and tests.

The codec is two callables. `encode` takes a value and returns one valid JSON
value as text or UTF-8 bytes; it raises `TypeError` or `ValueError` for an
unsupported value. `decode` accepts text, bytes, or a byte array and raises
`ValueError` for invalid JSON. `set_codec(encode, decode)` installs the pair —
a library's own functions plug in directly, for example
`set_codec(orjson.dumps, orjson.loads)`. Set it once at startup; the
functions must be safe to call from any thread.
"""

import annotationlib
import builtins
import json as json_module
import math
import sys
from collections.abc import Callable, Iterator, Mapping
from enum import Enum
from types import NoneType, UnionType
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    ForwardRef,
    Literal,
    NotRequired,
    ReadOnly,
    Required,
    TypeAliasType,
    Union,
    cast,
    get_args,
    get_origin,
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


def _is_stdlib_codec() -> bool:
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
_BUILTINS: Mapping[str, Any] = builtins.__dict__
# (required_keys, ((key, allowed_types, allowed_literals), ...))
type _FieldRule = tuple[str, tuple[type, ...], tuple[Any, ...] | None]
type _SchemaRules = tuple[frozenset[str], tuple[_FieldRule, ...]]
_SCHEMA_RULES: dict[type, _SchemaRules] = {}
_SCHEMA_RULES_MAX = 512


class _UnresolvedMeta(type):
    """Sentinel type returned for unresolved forward references in PEP 563 strings.

    Accepts attribute access, subscripting, unions, and calls so outer wrappers
    like `NotRequired[SomeTypeCheckingOnlyType]` still evaluate cleanly while
    the unresolved inner type causes that field's value check to be skipped.
    """

    def __getattr__(cls, name: str) -> Any:
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        return cls

    def __getitem__(cls, item: Any) -> Any:
        return cls

    def __or__(cls, other: Any) -> Any:
        return cls

    def __ror__(cls, other: Any) -> Any:
        return cls


class _Unresolved(metaclass=_UnresolvedMeta):
    def __new__(cls, *args: Any, **kwargs: Any) -> Any:
        return cls


class _ForwardRefLocals(Mapping[str, Any]):
    __slots__ = ("_globals", "_locals")

    def __init__(
        self, globals_ns: Mapping[str, Any], locals_ns: Mapping[str, Any]
    ) -> None:
        self._globals = globals_ns
        self._locals = locals_ns

    def __getitem__(self, key: str) -> Any:
        if key in self._locals:
            return self._locals[key]
        if key in self._globals:
            return self._globals[key]
        if key in _BUILTINS:
            return _BUILTINS[key]
        return _Unresolved

    def __iter__(self) -> Iterator[str]:
        return iter(())

    def __len__(self) -> int:
        return 0


def _eval_annotation_str(
    expr: str,
    globals_ns: dict[str, Any],
    locals_ns: Mapping[str, Any],
) -> Any:
    try:
        return eval(expr, globals_ns, _ForwardRefLocals(globals_ns, locals_ns))
    except Exception:
        return _Unresolved


def _unwrap_qualifiers(
    hint: Any,
    globals_ns: dict[str, Any],
    locals_ns: Mapping[str, Any],
) -> tuple[Any, bool | None, set[int | str]]:
    """Unwrap outer TypedDict qualifiers, aliases, and forward refs.

    Returns `(inner_hint, required_override, seen)` where `required_override` is
    `True` if `Required` was seen, `False` if `NotRequired` was seen, else `None`.
    """
    req_override: bool | None = None
    seen: set[int | str] = set()
    while True:
        if hint is _Unresolved:
            break
        if isinstance(hint, str):
            if hint in seen:
                return _Unresolved, req_override, seen
            seen.add(hint)
            hint = _eval_annotation_str(hint, globals_ns, locals_ns)
            continue
        if isinstance(hint, ForwardRef):
            arg = hint.__forward_arg__
            if arg in seen:
                return _Unresolved, req_override, seen
            seen.add(arg)
            hint = _eval_annotation_str(arg, globals_ns, locals_ns)
            continue
        if isinstance(hint, TypeAliasType):
            alias_id = id(hint)
            if alias_id in seen:
                return _Unresolved, req_override, seen
            seen.add(alias_id)
            try:
                hint = hint.__value__
            except NameError:
                return _Unresolved, req_override, seen
            continue
        origin = get_origin(hint)
        if origin is NotRequired:
            if req_override is None:
                req_override = False
            args = get_args(hint)
            hint = args[0] if args else _Unresolved
            continue
        if origin is Required:
            if req_override is None:
                req_override = True
            args = get_args(hint)
            hint = args[0] if args else _Unresolved
            continue
        if origin is ReadOnly or origin is Annotated:
            args = get_args(hint)
            hint = args[0] if args else _Unresolved
            continue
        break
    return hint, req_override, seen


def _collect_hint(
    hint: Any,
    globals_ns: dict[str, Any],
    locals_ns: Mapping[str, Any],
    seen: set[int | str],
    allowed_types: set[type],
    allowed_literals: list[Any],
) -> bool:
    """Collect allowed scalar types and literal values; False if unchecked."""
    if hint is _Unresolved:
        return False
    if hint is None:
        allowed_types.add(NoneType)
        return True
    if hint in _SCALARS:
        allowed_types.add(hint)
        return True
    if isinstance(hint, str):
        if hint in seen:
            return False
        seen.add(hint)
        try:
            resolved = _eval_annotation_str(hint, globals_ns, locals_ns)
            return _collect_hint(
                resolved, globals_ns, locals_ns, seen, allowed_types, allowed_literals
            )
        finally:
            seen.discard(hint)
    if isinstance(hint, ForwardRef):
        arg = hint.__forward_arg__
        if arg in seen:
            return False
        seen.add(arg)
        try:
            resolved = _eval_annotation_str(arg, globals_ns, locals_ns)
            return _collect_hint(
                resolved, globals_ns, locals_ns, seen, allowed_types, allowed_literals
            )
        finally:
            seen.discard(arg)
    if isinstance(hint, TypeAliasType):
        alias_id = id(hint)
        if alias_id in seen:
            return False
        seen.add(alias_id)
        try:
            try:
                value = hint.__value__
            except NameError:
                return False
            return _collect_hint(
                value, globals_ns, locals_ns, seen, allowed_types, allowed_literals
            )
        finally:
            seen.discard(alias_id)
    origin = get_origin(hint)
    if origin is Annotated or origin is ReadOnly:
        args = get_args(hint)
        if not args:
            return False
        return _collect_hint(
            args[0], globals_ns, locals_ns, seen, allowed_types, allowed_literals
        )
    if origin in (Union, UnionType):
        members = get_args(hint)
        if not members:
            return False
        return all(
            _collect_hint(
                member, globals_ns, locals_ns, seen, allowed_types, allowed_literals
            )
            for member in members
        )
    if origin is Literal:
        lits = get_args(hint)
        if not lits:
            return False
        for v in lits:
            if isinstance(v, Enum):
                v = v.value
                if type(v) is not str and type(v) is not int:
                    return False
            elif type(v) not in _SCALARS:
                return False
            if type(v) is float and not math.isfinite(v):
                continue
            allowed_literals.append(v)
        return True
    return False


def _schema_rules(schema: type) -> _SchemaRules:
    if (rules := _SCHEMA_RULES.get(schema)) is not None:
        return rules
    required: set[str] = set(
        cast(frozenset[str], getattr(schema, "__required_keys__", frozenset()))
    )
    field_defs: dict[str, tuple[type, Any]] = {}
    for cls in reversed(schema.__mro__):
        if not is_typeddict(cls):
            continue
        for key, raw_hint in annotationlib.get_annotations(
            cls, format=annotationlib.Format.FORWARDREF
        ).items():
            if key not in field_defs or (
                raw_hint is not field_defs[key][1] and raw_hint != field_defs[key][1]
            ):
                field_defs[key] = (cls, raw_hint)

    ns_cache: dict[type, tuple[dict[str, Any], dict[str, Any]]] = {}
    typed: list[_FieldRule] = []
    for key, (owner, raw_hint) in field_defs.items():
        if owner not in ns_cache:
            mod = sys.modules.get(owner.__module__)
            globals_ns = vars(mod) if mod is not None else {}
            locals_ns = {
                tp.__name__: tp for tp in getattr(owner, "__type_params__", ())
            }
            ns_cache[owner] = (globals_ns, locals_ns)
        globals_ns, locals_ns = ns_cache[owner]

        hint, req_override, seen = _unwrap_qualifiers(raw_hint, globals_ns, locals_ns)
        if req_override is False:
            required.discard(key)
        elif req_override is True:
            required.add(key)

        allowed_types: set[type] = set()
        allowed_literals: list[Any] = []
        if not _collect_hint(
            hint, globals_ns, locals_ns, seen, allowed_types, allowed_literals
        ):
            continue  # list, nested dict, Any, unresolved forward ref: not checked
        if float in allowed_types:
            allowed_types.add(int)  # JSON `5` is a valid float
        typed.append(
            (
                key,
                tuple(allowed_types),
                tuple(allowed_literals) if allowed_literals else None,
            )
        )
    rules = (frozenset(required), tuple(typed))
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
        if val_type is float and not math.isfinite(val):
            raise RequestBodyError(400, f"Invalid {invalid_label}: {key}")
        ok = val_type in allowed_types
        if not ok and allowed_literals is not None:
            ok = any(type(lit) is val_type and lit == val for lit in allowed_literals)
        if not ok:
            raise RequestBodyError(400, f"Invalid {invalid_label}: {key}")


def _check_json_content_type(req: Request) -> None:
    raw = req.headers.unsafe_get(b"content-type")
    if not raw or not raw.strip():
        return
    media = raw.split(b";", 1)[0].strip().lower()
    if media == b"application/json":
        return
    if media.endswith(b"+json") and len(media.split()) == 1:
        type_part, sep, sub_part = media.partition(b"/")
        if sep and type_part and b"/" not in sub_part and len(sub_part) > 5:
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

    When `schema` is given, Stario validates the top level of the JSON object:
    - every required key must be present (honoring `total=False`, `Required`,
      and `NotRequired`);
    - values of `str`, `int`, `float`, `bool`, `None`, `Literal[...]`, and
      unions of those must match their declared JSON type (`int` passes for
      `float`; non-finite floats are rejected; `bool` does not pass for `int`);
    - lists, nested objects, unsupported types, and extra keys not named by
      `schema` pass through unchecked.

    Raises `RequestBodyError`:
    - `415` when `Content-Type` is present and not JSON (`application/json` or
      `*/*+json`);
    - `413` when the body exceeds `max_size` (or `RequestPolicy.max_body_bytes`);
    - `408` when the upload stalls;
    - `400` when the body is empty, invalid JSON, too deeply nested, or does not
      match `schema`.
    """
    if schema is not None and (
        not isinstance(schema, type)
        or (schema not in _SCHEMA_RULES and not is_typeddict(schema))
    ):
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
    "loads",
    "read_json",
    "set_codec",
]
