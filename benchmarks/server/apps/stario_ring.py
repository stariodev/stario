"""The Stario app on ringloop (Linux io_uring with epoll fallback).

    RINGLOOP_BACKEND=uring|epoll python -m apps.stario_ring

STARIO_THREADS=N (free-threaded 3.14t) runs N event-loop threads matching
the leader loop's class and backend.
"""

import asyncio
import os
import sys

import ringloop
from stario import serve

from apps.stario_app import bootstrap

WANT = os.environ.get("RINGLOOP_BACKEND")


def fail(message: str) -> None:
    print(f"stario_ring: {message}", file=sys.stderr, flush=True)
    os._exit(1)


if int(os.environ.get("STARIO_THREADS", "1")) > 1 and sys._is_gil_enabled():
    fail("STARIO_THREADS>1 requires free-threaded Python with the GIL disabled")


async def main() -> None:
    loop = asyncio.get_running_loop()
    backend = getattr(loop, "backend", None)
    if WANT and backend != WANT:
        fail(f"asked for backend {WANT!r}, got {backend!r}")
    print(
        f"stario_ring: ringloop backend={backend} gil={sys._is_gil_enabled()}",
        file=sys.stderr,
        flush=True,
    )
    await serve(bootstrap)


ringloop.run(main())
