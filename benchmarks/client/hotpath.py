"""Which shared objects does one client request touch? (rule 2 of section 7)

On a free-threaded build every reference-count write to an object that
several threads use is an atomic add on one cache line. A request that
reaches such an object from N loops at once pays for it N times over:
docs/client-design.md, section 7, gives ~1.4 us a touch with 8 threads.

This script sends requests through a `Client` to a Stario app on loopback,
records every line of Python that runs during the last of them
(`sys.monitoring`), and reads the bytecode of those lines for loads that write the
reference count of a shared object:

- a global that is not a function, class or module, and is not immortal
  (a compiled regex, a frozenset, a dict, a float);
- an attribute read from a module (`asyncio.current_task`);
- a constant that is not immortal (a tuple, frozenset or float from a `.pyc`);
- with a shared client: an attribute of the client or its transport
  (`self.<name>` in their methods) that is not immortal.

    .venv-ft/bin/python benchmarks/client/hotpath.py          # Stario's code only
    .venv-ft/bin/python benchmarks/client/hotpath.py --all    # the standard library too

`hot_path_findings()` is what `tests/test_client_threads.py` checks. Needs
Python 3.14 (`sys._is_immortal`).
"""

from __future__ import annotations

import argparse
import asyncio
import dis
import inspect
import sys
import types
from collections.abc import Iterable
from typing import Any

_TOOL = 4
_SELF = object()  # marks "the last load was `self`"  # a sys.monitoring tool id that profilers leave alone

# Stario's own modules on the request path. Anything else that runs is the
# standard library or the test's own code.
_OURS = ("stario/http/client/", "stario/http/headers", "stario/cookies")


def _is_immortal(obj: object) -> bool:
    return bool(sys._is_immortal(obj))  # type: ignore[attr-defined]


def _deferred(obj: object) -> bool:
    """Objects the interpreter loads without writing their reference count."""
    if isinstance(obj, types.FunctionType):
        return not obj.__code__.co_flags & 0x10  # CO_NESTED functions are not
    return isinstance(obj, (type, types.ModuleType, types.BuiltinFunctionType))


def _self_attribute(instance: object, name: str) -> object | None:
    """What `self.<name>` loads from `instance`; None for a method or property."""
    found = inspect.getattr_static(type(instance), name, None)
    if isinstance(found, (types.FunctionType, property, staticmethod, classmethod)):
        return None
    return vars(instance).get(name, found)


def _findings(
    code: types.CodeType,
    globals_: dict[str, Any],
    lines: set[int],
    instance: object | None = None,
) -> Iterable[str]:
    builtins_ = globals_.get("__builtins__", {})
    if isinstance(builtins_, types.ModuleType):
        builtins_ = vars(builtins_)
    previous: Any = None
    for ins in dis.get_instructions(code):
        if ins.positions is None or ins.positions.lineno not in lines:
            previous = None
            continue  # a line that did not run in the traced request
        name = ins.opname
        if instance is not None and name.startswith("LOAD_FAST"):
            # LOAD_FAST_BORROW_LOAD_FAST_BORROW loads two: the last one counts.
            last = ins.argval[-1] if isinstance(ins.argval, tuple) else ins.argval
            previous = _SELF if last == "self" else None
            continue
        if name == "LOAD_ATTR" and previous is _SELF:
            obj = _self_attribute(instance, ins.argval)
            if obj is not None and not _is_immortal(obj) and not _deferred(obj):
                yield f"self.{ins.argval} ({type(obj).__name__})"
            previous = None
            continue
        if name == "LOAD_GLOBAL":
            key = ins.argval
            obj = globals_.get(key, builtins_.get(key))
            if obj is not None and not _is_immortal(obj) and not _deferred(obj):
                yield f"global {key!r} ({type(obj).__name__})"
            previous = obj
            continue
        if name == "LOAD_ATTR" and isinstance(previous, types.ModuleType):
            obj = getattr(previous, ins.argval, None)
            if obj is not None and not _is_immortal(obj):
                yield f"{previous.__name__}.{ins.argval} ({type(obj).__name__})"
        elif name in ("LOAD_CONST", "LOAD_SMALL_INT"):
            obj = ins.argval
            if (
                name == "LOAD_CONST"
                and not isinstance(obj, (str, types.CodeType))
                and obj is not None
            ):
                real = code.co_consts[ins.arg] if ins.arg is not None else obj
                if not _is_immortal(real):
                    yield f"constant {obj!r}"
        previous = None


def _our_code() -> list[types.CodeType]:
    """Every code object of Stario's modules on the request path."""
    found: list[types.CodeType] = []
    seen: set[int] = set()

    def add(code: types.CodeType) -> None:
        if id(code) in seen:
            return
        seen.add(id(code))
        found.append(code)
        for const in code.co_consts:
            if isinstance(const, types.CodeType):
                add(const)

    for module in list(sys.modules.values()):
        path = getattr(module, "__file__", None) or ""
        if not path.endswith(".py") or not any(part in path for part in _OURS):
            continue
        todo = list(vars(module).values())
        while todo:
            value = todo.pop()
            if isinstance(value, (staticmethod, classmethod)):
                todo.append(value.__func__)
            elif isinstance(value, property):
                todo.extend(f for f in (value.fget, value.fset, value.fdel) if f)
            elif getattr(value, "__module__", None) != module.__name__:
                continue
            elif isinstance(value, types.FunctionType):
                add(value.__code__)
            elif isinstance(value, type):
                todo.extend(vars(value).values())
    return found


def _owner_globals(code: types.CodeType) -> dict[str, Any] | None:
    """The globals of the module `code` was compiled in."""
    for module in list(sys.modules.values()):
        path = getattr(module, "__file__", None)
        if path and path == code.co_filename:
            return vars(module)
    return None


def findings_for(
    codes: dict[types.CodeType, set[int]],
    *,
    ours_only: bool = True,
    instances: dict[str, object] | None = None,
) -> dict[str, list[str]]:
    """What the lines that ran (`codes`: code object -> line numbers) load.

    `instances` maps a class name to the object its methods' `self` was
    (the shared client and transport): their attribute loads count too.
    """
    out: dict[str, list[str]] = {}
    for code, lines in codes.items():
        if ours_only and not any(part in code.co_filename for part in _OURS):
            continue
        globals_ = _owner_globals(code)
        if globals_ is None:
            continue
        owner = code.co_qualname.split(".", 1)[0]
        instance = (instances or {}).get(owner)
        found = sorted(set(_findings(code, globals_, lines, instance)))
        if found:
            short = code.co_filename.rsplit("site-packages/", 1)[-1].rsplit("src/", 1)[
                -1
            ]
            out[f"{short}:{code.co_firstlineno} {code.co_qualname}"] = found
    return out


def _middleware(send: Any) -> Any:
    async def with_header(request: Any) -> Any:
        request.headers.set("x-traced", "1")
        return await send(request)

    return with_header


def hot_path_findings(
    *,
    http2: bool = False,
    ours_only: bool = True,
    base_url: bool = True,
    shared: bool = False,
    events: bool = False,
) -> dict[str, list[str]]:
    """Run requests to a loopback app; what the last one touched, by function.

    `shared`: a shared client (`shared=True`) with default params and two
    middleware layers, whose attribute loads are checked too (`self.<name>`
    in `Client` and `Transport` methods). `events`: each request is a
    stream of server-sent events read with `iter_events()`.
    """
    from stario import App, Client, Route
    from stario.http.client import Transport
    from stario.http.compression import CompressionConfig
    from stario.telemetry.noop import NoOpTracer
    from stario_cython.protocol import Connections, HttpProtocol

    seen: dict[types.CodeType, set[int]] = {}
    instances: dict[str, object] = {}

    async def main() -> None:
        loop = asyncio.get_running_loop()
        app = App()

        async def hello(c: Any, w: Any) -> None:
            w.text("hello")

        async def feed(c: Any, w: Any) -> None:
            w.headers.set("content-type", "text/event-stream")
            w.write_headers(200)
            w.write(b"event: e\nid: 1\ndata: one\n\n")
            await w.drain()
            w.write(b"data: two\ndata: lines\n\n")
            w.end()

        app.add(Route("GET", "/hello"), hello)
        app.add(Route("GET", "/events"), feed)
        connections = Connections()

        def factory() -> HttpProtocol:
            return HttpProtocol(
                loop, app, NoOpTracer(), CompressionConfig(), connections
            )

        server = await loop.create_server(factory, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        origin = f"http://127.0.0.1:{port}"
        transport = Transport(http2=http2, cleartext_http2=http2, shared=shared)
        extra: dict[str, Any] = {}
        if shared:
            extra = {"params": {"v": "1"}, "middleware": [_middleware, _middleware]}
        async with Client(
            base_url=origin if base_url else "",
            transport=transport,
            shared=shared,
            **extra,
        ) as client:
            if shared:
                instances["Client"], instances["Transport"] = client, transport
            name = "/events" if events else "/hello"
            path = name if base_url else f"{origin}{name}"

            async def one() -> None:
                if not events:
                    (await client.get(path)).raise_for_status()
                    return
                async with client.stream("GET", path) as response:
                    got = [event async for event in response.iter_events()]
                assert len(got) == 2, got

            for _ in range(20):
                await one()
            mon = sys.monitoring
            ours: list[types.CodeType] = []
            mon.use_tool_id(_TOOL, "stario-hotpath")
            try:

                def record(code: types.CodeType, line: int) -> None:
                    seen.setdefault(code, set()).add(line)

                mon.register_callback(_TOOL, mon.events.LINE, record)
                ours = _our_code() if ours_only else []
                if ours:  # only Stario's code is instrumented: fast
                    for code in ours:
                        mon.set_local_events(_TOOL, code, mon.events.LINE)
                else:
                    mon.set_events(_TOOL, mon.events.LINE)
                await one()
            finally:
                for code in ours:
                    mon.set_local_events(_TOOL, code, 0)
                mon.set_events(_TOOL, 0)
                mon.free_tool_id(_TOOL)
        server.close()
        for protocol in list(connections):  # keep-alive ends here, not at a timeout
            if protocol.transport is not None:
                protocol.transport.abort()
        await server.wait_closed()

    asyncio.run(main())
    return findings_for(seen, ours_only=ours_only, instances=instances)


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument(
        "--all", action="store_true", help="the standard library's functions too"
    )
    p = ap.parse_args()
    total = 0
    for events in (False, True):
        for http2 in (False, True):
            for base_url, shared in ((True, False), (False, False), (True, True)):
                found = hot_path_findings(
                    http2=http2,
                    ours_only=not p.all,
                    base_url=base_url,
                    shared=shared,
                    events=events,
                )
                label = (
                    f"{'h2' if http2 else 'h1'}, "
                    f"{'base_url' if base_url else 'absolute URL'}"
                    + (", shared client with params and middleware" if shared else "")
                    + (", server-sent events (iter_events)" if events else "")
                )
                print(
                    f"\n{label}: {sum(map(len, found.values()))} loads of shared objects"
                )
                for where, what in found.items():
                    print(f"  {where}")
                    for item in what:
                        print(f"      {item}")
                total += len(found)
    return 1 if total else 0


if __name__ == "__main__":
    sys.exit(main())
