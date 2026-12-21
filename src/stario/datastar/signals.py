"""Read Datastar request signals, and tell a Datastar request from a page load."""

from types import NoneType, UnionType
from typing import (
    Any,
    TypedDict,
    Union,
    cast,
    get_args,
    get_origin,
    get_type_hints,
    is_typeddict,
    overload,
)

from stario.exceptions import RequestBodyError
from stario.http.request import Request
from stario.json import loads as json_loads
from stario_cython.markup import fragment_cache


class FileSignal(TypedDict):
    """One file value nested inside a Datastar signals object.

    Datastar encodes file inputs bound with `data-bind` as signal values, not as
    `multipart/form-data`. `contents` is base64 text; `mime` may be `None`.

    ```python
    payload = await read_signals(req)
    avatar: FileSignal = payload["avatar"]
    ```
    """

    name: str
    contents: str
    mime: str | None


@overload
async def read_signals(
    req: Request, *, max_size: int | None = None
) -> dict[str, Any]: ...


@overload
async def read_signals[T](
    req: Request, schema: type[T], *, max_size: int | None = None
) -> T: ...


async def read_signals(
    req: Request, schema: type[Any] | None = None, *, max_size: int | None = None
) -> Any:
    """Parse the JSON signals blob Datastar sends.

    `GET`, `HEAD`, and `DELETE` use the `datastar` query parameter. Other methods
    use the request body, limited by `max_size` as in `Request.body()`. Pass a
    larger `max_size` for signals that carry a `FileSignal`.

    This is convenience parsing only. Incoming signals are untrusted; validate
    types, sizes, and nested shapes before using them as application data.
    Signal names pass through unchanged; names starting with `_` are Datastar
    local signals, so the browser does not send them by default and they are
    missing here. Nested client state arrives as nested JSON objects.

    ```python
    from stario import Route
    from stario.datastar import SSE, read_signals

    ACTION = Route("POST", "/action")

    async def action(c, w):
        sig = await read_signals(c.req)
        SSE(w).patch_signals({"n": int(sig.get("n", 0)) + 1})
    ```

    Pass a `TypedDict` class as `schema` to type the result. The type checker
    then knows each key and its type. Stario checks the top level of the
    blob against the class and raises `RequestBodyError` (400) when:

    - a required key is missing;
    - a value of a `str`, `int`, `float` or `bool` key (or a union of these
      with `None`) has another JSON type. An `int` passes for `float`.

    Stario does not check other values (lists, nested objects, `FileSignal`)
    or keys the class does not name; they pass through unchanged.

    ```python
    from typing import NotRequired, TypedDict

    class Counter(TypedDict):
        n: int
        step: NotRequired[int]

    async def action(c, w):
        sig = await read_signals(c.req, Counter)  # sig: Counter
        SSE(w).patch_signals({"n": sig["n"] + sig.get("step", 1)})
    ```
    """
    if schema is not None and schema not in _RULES and not is_typeddict(schema):
        raise TypeError(
            f"read_signals() schema must be a TypedDict class, not {schema!r}"
        )
    if req.method.upper() in ("GET", "HEAD", "DELETE"):
        raw = req.query.get("datastar", "")
    else:
        raw = await req.body(max_size=max_size)

    signals: dict[str, Any] = {}
    if raw not in ("", b""):
        try:
            value = json_loads(raw)
        except (ValueError, RecursionError) as exc:
            # RecursionError: nesting deeper than the decoder's limit (stdlib
            # json raises it unwrapped; orjson caps depth with a ValueError).
            raise RequestBodyError(400, "Invalid Datastar signals") from exc
        if not isinstance(value, dict):
            raise RequestBodyError(400, "Invalid Datastar signals")
        signals = cast(dict[str, Any], value)

    if schema is not None:
        _check(signals, schema)
    return signals


_SCALARS = (str, int, float, bool, NoneType)
# The required keys of a schema, and the JSON types each scalar key accepts.
type _Rules = tuple[frozenset[str], tuple[tuple[str, tuple[type, ...]], ...]]
_RULES: dict[type, _Rules] = fragment_cache()
_RULES_CACHE_MAX = 512


def _rules(schema: type) -> _Rules:
    """Required keys and `(key, JSON types)` per scalar key, once per class."""
    if (rules := _RULES.get(schema)) is not None:
        return rules
    typed: list[tuple[str, tuple[type, ...]]] = []
    for key, hint in get_type_hints(schema).items():
        origin = get_origin(hint)
        members = get_args(hint) if origin in (Union, UnionType) else (hint,)
        if not all(m in _SCALARS for m in members):
            continue  # a list, a nested object, Any: not checked
        allowed = set(members)
        if float in allowed:
            allowed.add(int)  # JSON `5` is a valid float
        typed.append((key, tuple(allowed)))
    rules = (cast(frozenset[str], schema.__required_keys__), tuple(typed))
    if len(_RULES) < _RULES_CACHE_MAX:
        _RULES.setdefault(schema, rules)
    return rules


def _check(signals: dict[str, Any], schema: type) -> None:
    required, typed = _rules(schema)
    if not (required <= signals.keys()):
        missing = required - signals.keys()
        raise RequestBodyError(
            400, f"Missing Datastar signals: {', '.join(sorted(missing))}"
        )
    for key, allowed in typed:
        if key not in signals:
            continue
        # JSON decoders yield exact scalar types; checking `type(value) not in
        # allowed` also rejects `bool` for an `int` key in one check.
        if type(signals[key]) not in allowed:
            raise RequestBodyError(400, f"Invalid Datastar signal: {key}")


def is_datastar(req: Request) -> bool:
    """True when Datastar sent `req` (it carries the `Datastar-Request` header).

    A Datastar request takes SSE events or a 204; a plain request takes a
    page or a redirect. Branch on this where both reach one handler, for
    example a sign-in guard:

    ```python
    if is_datastar(c.req):
        SSE(w).navigate(LOGIN.href())
    else:
        w.redirect(LOGIN.href(), status=303)
    ```

    Datastar's fetch follows a redirect itself and does not move the address
    bar, so a Datastar request takes `navigate`, not `w.redirect()`.
    """
    return req.headers.unsafe_get(b"datastar-request") is not None
