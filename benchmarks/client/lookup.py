"""How a shared client should find the state of the running event loop.

Backs docs/client-design.md, section 7. Pure-Python stand-ins, so read the
order, not the absolute numbers: the real lookup is Cython.

    python3.14  benchmarks/client/lookup.py
    python3.14t benchmarks/client/lookup.py     # adds the 8-thread columns

Part 1 measures what a call costs before any lookup, when one object is
shared by every thread. Part 2 measures each lookup on top of that.
"""

import asyncio
import ctypes
import sys
import threading
import time

N = 500_000
THREADS = 8
FREE = hasattr(sys, "_is_gil_enabled") and not sys._is_gil_enabled()


def immortalize(obj: object) -> None:
    """Benchmark-only stand-in for stario_immortalize: on a free-threaded
    build, set ob_ref_local to the immortal value. Call from the thread that
    made the object, before any other thread has seen it."""
    if not FREE:
        return
    local = ctypes.c_uint32.from_address(id(obj) + 12)
    assert 0 < local.value < 1000, "unexpected object layout"
    local.value = 0xFFFFFFFF


immortalize(asyncio.get_running_loop)


class State:
    __slots__ = ("loop",)

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop


class PerThread(threading.local):
    state: State | None = None


class Client:
    def __init__(self, *, immortal: bool) -> None:
        self.typed = PerThread()
        self.by_loop: dict[asyncio.AbstractEventLoop, State] = {}
        self.lock = threading.Lock()
        if immortal:
            for obj in (self, self.typed, self.by_loop, self.lock):
                immortalize(obj)

    def make(self, loop):
        state = State(loop)
        self.typed.state = state
        with self.lock:
            self.by_loop[loop] = state
        loop._stario_state = state
        loop._stario_table = {self: state}
        return state

    # Part 1 -------------------------------------------------------------
    def bare_call(self):
        return None

    def loop_via_module_attribute(self):
        return asyncio.get_running_loop()

    def loop_via_direct_reference(self, _get=asyncio.get_running_loop):
        return _get()

    # Part 2 -------------------------------------------------------------
    def slot_on_loop(self, _get=asyncio.get_running_loop):
        return _get()._stario_state

    def dict_on_loop_by_client(self, _get=asyncio.get_running_loop):
        return _get()._stario_table[self]

    def shared_dict_by_loop(self, _get=asyncio.get_running_loop):
        return self.by_loop[_get()]

    def thread_local(self):
        return self.typed.state

    def thread_local_with_loop_check(self, _get=asyncio.get_running_loop):
        state = self.typed.state
        if state is None or state.loop is not _get():
            state = self.make(_get())
        return state

    def shared_dict_by_loop_locked(self, _get=asyncio.get_running_loop):
        with self.lock:
            return self.by_loop[_get()]


async def measure(fn) -> float:
    for _ in range(20_000):
        fn()
    start = time.perf_counter_ns()
    for _ in range(N):
        fn()
    return (time.perf_counter_ns() - start) / N


def run(client: Client, name: str, threads: int, repeat: int = 3) -> float:
    def once() -> float:
        results: list[float] = []
        barrier = threading.Barrier(threads)

        async def body() -> float:
            client.make(asyncio.get_running_loop())
            barrier.wait()
            return await measure(getattr(client, name))

        workers = [threading.Thread(target=lambda: results.append(asyncio.run(body()))) for _ in range(threads)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        return sorted(results)[len(results) // 2]

    return min(once() for _ in range(repeat))


def main() -> None:
    print(f"python {sys.version.split()[0]}, GIL {'off' if FREE else 'on'}; ns per call, median thread")
    shared, immortal = Client(immortal=False), Client(immortal=True)
    many = f"{THREADS} threads"

    print("\nPart 1: a call on an object every thread shares")
    print(f"{'':44} {'1 thread':>9}" + (f" {many:>10}" if FREE else ""))
    rows = [
        ("bare method call, normal object", shared, "bare_call"),
        ("bare method call, immortal object", immortal, "bare_call"),
        ("+ asyncio.get_running_loop() by module name", immortal, "loop_via_module_attribute"),
        ("+ get_running_loop held directly", immortal, "loop_via_direct_reference"),
    ]
    for label, client, name in rows:
        line = f"{label:44} {run(client, name, 1):7.1f}"
        if FREE:
            line += f"   {run(client, name, THREADS):8.1f}"
        print(line)

    print("\nPart 2: the lookup, added to a bare call on an immortal client")
    print(f"{'':44} {'1 thread':>9}" + (f" {many:>10}" if FREE else ""))
    base1 = run(immortal, "bare_call", 1)
    base8 = run(immortal, "bare_call", THREADS) if FREE else 0.0
    for name in ("slot_on_loop", "dict_on_loop_by_client", "shared_dict_by_loop", "thread_local",
                 "thread_local_with_loop_check", "shared_dict_by_loop_locked"):
        line = f"{name:44} {run(immortal, name, 1) - base1:7.1f}"
        if FREE:
            line += f"   {run(immortal, name, THREADS) - base8:8.1f}"
        print(line)


if __name__ == "__main__":
    main()
