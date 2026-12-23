"""Runtime top-level `TypedDict` schema validation for `read_json` and `read_signals`.

Kept out of `stario.json` so callers that only encode or decode JSON (such as
`stario.http.client`) do not load `annotationlib`, `enum`, and the `TypedDict`
annotation resolver at import time.
"""

import annotationlib
import builtins
import math
import sys
from collections.abc import Iterator, Mapping
from enum import Enum
from types import NoneType, UnionType
from typing import (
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
)

from stario.exceptions import RequestBodyError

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


def ensure_typeddict_schema(schema: Any, *, caller: str) -> None:
    """Validate that `schema` is a `TypedDict` class before parsing the body."""
    if not isinstance(schema, type) or (
        schema not in _SCHEMA_RULES and not is_typeddict(schema)
    ):
        raise TypeError(f"{caller}() schema must be a TypedDict class, not {schema!r}")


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
