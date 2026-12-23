"""Tiny process-local pub/sub for dotted subjects and prefix wildcards.

- `publish` is synchronous and thread-safe — safe from worker threads, asyncio
  tasks, or sync code on the loop thread
- subscriptions bind to the asyncio loop that registered them; consume only there
- not a broker: no cross-process delivery, durability, replay, or global ordering
- use NATS, Redis, or another broker when you need multiprocess fanout or
  backpressure policy

**Subjects** (publish): exact, non-empty dotted strings — no wildcards.

**Patterns** (subscribe): exact subject, trailing `prefix.*`, or `*`.

**Threading**: `Relay._lock` protects the subscriber registry. Each subscription
has an `_inbox_lock` guarding its pending queue and waiter future so a worker
thread can `publish` while a handler awaits the next message on the owning loop.
A cross-loop publish appends under that lock and schedules one
`loop.call_soon_threadsafe` wake per burst, only while a `receive()` is blocked.

`RelaySubscription` is an opaque handle — enter with `async with`, then
consume with `receive()` or `async for`.
"""

from __future__ import annotations

from asyncio import AbstractEventLoop, Future, get_running_loop
from collections import deque
from collections.abc import AsyncIterator
from contextlib import suppress
from threading import Lock
from types import TracebackType
from typing import Self

from stario.exceptions import StarioError, StarioRuntime

# Message: (subject, data)
type Msg[T] = tuple[str, T]


def _pattern_covers(broad: str, narrow: str) -> bool:
    # True if every subject matched by `narrow` is also matched by `broad`.
    # Used to collapse overlapping subscribe patterns into a minimal set.
    if broad == "*":
        return True
    if broad.endswith(".*"):
        # Compare against the "prefix." boundary (keep the trailing dot) so
        # "ab.*" does not spuriously cover "abc.x".
        return narrow.startswith(broad[:-1])
    return broad == narrow


def _valid_subject(value: str) -> bool:
    # Exact dotted subject: non-empty, no wildcards, no leading/trailing dots,
    # no empty segments.
    if not value or "*" in value:
        return False
    if value[0] == "." or value[-1] == ".":
        return False
    return ".." not in value


# Subjects up to this long keep their lookup keys in `Relay._keys`, at most
# `_KEYS_CACHE_SIZE` of them; a longer one is rare and recomputed each time.
_KEYS_CACHE_CHARS = 256
_KEYS_CACHE_SIZE = 1024


def _matching_patterns(subject: str, prefixes: tuple[int, ...]) -> tuple[str, ...]:
    """Registry keys that can match an exact subject: exact, `prefix.*`, then `*`.

    `prefixes` holds the lengths of the registered `prefix.` parts, longest
    first, so a subject costs one slice per registered prefix length rather
    than one per dot: a request-derived subject such as `room.a.a.a...`
    (thousands of dots) used to build every prefix of itself.
    """
    out = [subject]
    size = len(subject)
    for length in prefixes:
        if length < size and subject[length - 1] == ".":
            out.append(subject[:length] + "*")
    out.append("*")
    return tuple(out)


def _deduplicate_patterns(patterns: tuple[str, ...]) -> tuple[str, ...]:
    """Validate and merge overlapping patterns."""
    kept: list[str] = []
    for pattern in dict.fromkeys(patterns):
        if not pattern:
            raise StarioError("subscription patterns must be non-empty")
        # Accept only "*", a trailing "prefix.*", or an exact dotted subject.
        valid = (
            pattern == "*"
            or (
                pattern.endswith(".*")
                and pattern.count("*") == 1
                and _valid_subject(pattern[:-2])
            )
            or _valid_subject(pattern)
        )
        if not valid:
            raise StarioError(
                "patterns must be exact dot-separated subjects, '*', or "
                "trailing 'prefix.*'",
            )
        # Drop this pattern if a kept one already covers it; otherwise drop any
        # kept patterns it subsumes. The result is a minimal, non-overlapping set,
        # so no single subject can match two of a subscription's patterns — that is
        # what makes delivery at-most-once without de-duplicating at publish time.
        if any(_pattern_covers(existing, pattern) for existing in kept):
            continue
        kept = [existing for existing in kept if not _pattern_covers(pattern, existing)]
        kept.append(pattern)
    return tuple(kept)


class RelaySubscription[T]:
    """Opaque `Relay.subscribe` handle — enter before receiving messages."""

    __slots__ = (
        "_inbox_lock",
        "_items",
        "_latest",
        "_maxsize",
        "_relay",
        "_waiter",
        "_wake_pending",
        "active",
        "dropped",
        "generation",
        "loop",
        "patterns",
    )

    def __init__(
        self,
        relay: Relay[T],
        patterns: tuple[str, ...],
        *,
        maxsize: int | None = None,
        latest: bool = False,
    ) -> None:
        self._relay = relay
        self.patterns = patterns
        self._maxsize = maxsize
        self._latest = latest
        # Messages lost to bounded/latest inbox policy since registration.
        self.dropped = 0
        # Guards the inbox below so a worker-thread publish can hand a message to a
        # handler awaiting on the owning loop.
        self._inbox_lock = Lock()
        self.active = False
        # Bumped on register/unregister so in-flight deliveries after teardown are ignored.
        self.generation = 0
        # Messages delivered while no receive() is waiting. A deque in normal
        # mode; a subject-keyed dict in latest mode (insertion order = arrival).
        self._items: deque[Msg[T]] | dict[str, Msg[T]] = {} if latest else deque()
        # The loop that registered us; every delivery must land there.
        self.loop: AbstractEventLoop | None = None
        # The future a blocked receive() is awaiting, if any (at most one).
        self._waiter: Future[Msg[T]] | None = None
        # A cross-loop enqueue() already scheduled wake() on the owning loop.
        self._wake_pending = False

    def _register(self) -> None:
        loop = get_running_loop()
        with self._inbox_lock:
            if self.active:
                raise StarioRuntime("subscription is already active")
            self.dropped = 0
            # Reused handle: start clean so a prior enter's messages never surface.
            self._items.clear()
            self.loop = loop
            self._waiter = None
            self._wake_pending = False
            # Bump generation after loop is written so lock-free readers that see
            # this generation also see the new loop.
            self.generation += 1
        # Join the registry while still inactive; publish skips until active is set.
        relay = self._relay
        with relay._lock:
            for pat in self.patterns:
                bucket = relay._subs.get(pat)
                if bucket is None:
                    bucket = relay._subs[pat] = {}
                    relay._count_prefix(pat, 1)
                bucket[self] = None
                relay._snapshots.pop(pat, None)
        with self._inbox_lock:
            self.active = True

    def _detach_inbox_locked(
        self, expected_generation: int | None = None
    ) -> tuple[bool, Future[Msg[T]] | None, AbstractEventLoop | None]:
        """Under `_inbox_lock`, invalidate if generation matches; return waiter to cancel."""
        with self._inbox_lock:
            if (
                expected_generation is not None
                and self.generation != expected_generation
            ):
                return False, None, None
            self.active = False
            self.generation += 1
            self._items.clear()
            waiter = self._waiter
            self._waiter = None
            loop = self.loop
        return True, waiter, loop

    @staticmethod
    def _cancel_waiter(
        waiter: Future[Msg[T]] | None,
        loop: AbstractEventLoop | None,
    ) -> None:
        # Cancelling a Future schedules its callbacks via loop.call_soon, which
        # raises RuntimeError on a closed loop. A closed loop means the awaiting
        # coroutine is already gone (this happens when publish() reaps a dead
        # subscriber), so there is nothing to wake — skip the cancel.
        if (
            waiter is not None
            and not waiter.done()
            and loop is not None
            and not loop.is_closed()
        ):
            try:
                running = get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                waiter.cancel()
            else:
                with suppress(RuntimeError):
                    loop.call_soon_threadsafe(waiter.cancel)

    def _invalidate_inbox(self, *, expected_generation: int | None = None) -> bool:
        """Mark inactive, bump generation, and cancel any blocked receive."""
        detached, waiter, loop = self._detach_inbox_locked(expected_generation)
        if detached:
            self._cancel_waiter(waiter, loop)
        return detached

    async def receive(self) -> Msg[T]:
        """Wait for the next message on an active subscription."""
        loop = get_running_loop()
        with self._inbox_lock:
            if not self.active:
                raise StarioRuntime("subscription is not active")
            if self.loop is not loop:
                raise StarioRuntime(
                    "subscription must be consumed on its owning loop",
                )
            # Drain buffered messages first; only block when the inbox is empty.
            if self._items:
                return self._popleft_locked()
            # Single-consumer handle: a second concurrent receive() is a usage bug.
            if self._waiter is not None:
                raise StarioRuntime("subscription already has a pending receive")
            generation = self.generation
            waiter = loop.create_future()
            self._waiter = waiter
        try:
            return await waiter
        except BaseException:
            # Clear our slot unless deliver already consumed it (or a newer receive
            # replaced it after a cancellation woke us). If a message was delivered
            # into our waiter right as this task was cancelled, put it back at the
            # front of the inbox so the next receive() does not lose it.
            with self._inbox_lock:
                if self._waiter is waiter:
                    self._waiter = None
                elif (
                    waiter.done()
                    and not waiter.cancelled()
                    and self.active
                    and self.generation == generation
                ):
                    msg = waiter.result()
                    items = self._items
                    if isinstance(items, dict):
                        subject = msg[0]
                        if subject in items or (
                            self._maxsize is not None and len(items) >= self._maxsize
                        ):
                            self.dropped += 1
                        else:
                            self._items = {subject: msg, **items}
                    elif self._maxsize is not None and len(items) >= self._maxsize:
                        self.dropped += 1
                    else:
                        items.appendleft(msg)
            raise

    def _append_locked(self, msg: Msg[T]) -> None:
        # Inbox policy lives here so _deliver() and _enqueue() share it.
        items = self._items
        if isinstance(items, dict):
            subject = msg[0]
            if subject in items:
                # Newer value for a buffered subject replaces it, latest at end.
                del items[subject]
                self.dropped += 1
            elif self._maxsize is not None and len(items) >= self._maxsize:
                del items[next(iter(items))]
                self.dropped += 1
            items[subject] = msg
            return
        if self._maxsize is not None and len(items) >= self._maxsize:
            items.popleft()
            self.dropped += 1
        items.append(msg)

    def _popleft_locked(self) -> Msg[T]:
        items = self._items
        if isinstance(items, dict):
            return items.pop(next(iter(items)))
        return items.popleft()

    def _deliver(self, msg: Msg[T], generation: int) -> None:
        # Runs on the subscription's own loop (same-loop publishers call it
        # inline), so it may complete the waiter Future directly.
        with self._inbox_lock:
            # Stale delivery for a torn-down / re-registered subscription: drop it.
            if not self.active or self.generation != generation:
                return
            waiter = self._waiter
            if waiter is not None and not self._items:
                self._waiter = None
                if not waiter.done():
                    waiter.set_result(msg)
                    return
            self._append_locked(msg)
            self._hand_off_locked()

    def _enqueue(self, msg: Msg[T], generation: int) -> bool:
        """Buffer ``msg`` from any thread. True when the owning loop needs a wake.

        Only the Future hand-off is loop-affine; the deque is not. A
        cross-loop publisher appends under the inbox lock and hops to the
        loop only when a ``receive()`` is blocked and no hop is already in
        flight. A subscriber that keeps up costs its publisher no
        ``call_soon_threadsafe`` at all; a burst of N messages costs one.
        """
        with self._inbox_lock:
            if not self.active or self.generation != generation:
                return False
            self._append_locked(msg)
            if self._waiter is None or self._wake_pending:
                return False
            self._wake_pending = True
            return True

    def _wake(self, generation: int) -> None:
        """Hand buffered messages to a blocked receive(); scheduled by a cross-loop _enqueue()."""
        with self._inbox_lock:
            self._wake_pending = False
            if not self.active or self.generation != generation:
                return
            self._hand_off_locked()

    def _hand_off_locked(self) -> None:
        # Caller holds _inbox_lock and runs on the owning loop. Give the
        # oldest buffered message to a blocked receive(); a cancelled (done)
        # waiter leaves the message buffered for the next receive().
        waiter = self._waiter
        if waiter is None or not self._items:
            return
        self._waiter = None
        if not waiter.done():
            waiter.set_result(self._popleft_locked())

    async def __aenter__(self) -> Self:
        # Register on enter; unregister on exit — otherwise handles stay in
        # relay._subs and never get garbage-collected.
        self._register()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> bool:
        # Idempotent: we may already have been reaped (e.g. publish dropped a dead
        # sub) before the `async with` block exits.
        if self.active:
            self._relay._drop_subscription(self)
        return False

    def __aiter__(self) -> AsyncIterator[Msg[T]]:
        if not self.active:
            raise StarioRuntime("subscription must be used with async with")
        return self

    __anext__ = receive


class Relay[T]:
    """In-process publish/subscribe registry.

    Use `async with relay.subscribe(...) as sub:`, then consume with
    `sub.receive()` or `async for msg in sub`. Nothing is queued before enter.

    Dead subscribers (closed event loop) are removed silently; `publish` does not
    report delivery failures.
    """

    __slots__ = ("_keys", "_lock", "_prefix_counts", "_prefixes", "_snapshots", "_subs")

    def __init__(self) -> None:
        self._lock = Lock()
        # pattern -> subscriptions registered for it, in delivery order. A dict
        # keeps insertion order with O(1) add and remove, so N subscribers of
        # one pattern can leave without rebuilding the bucket N times.
        self._subs: dict[str, dict[RelaySubscription[T], None]] = {}
        # Lazy per-bucket tuple snapshots so publish() scans outside `_lock`.
        self._snapshots: dict[str, tuple[RelaySubscription[T], ...]] = {}
        # Registered `prefix.*` keys by the length of `prefix.`, and those
        # lengths longest first (see _matching_patterns). Guarded by `_lock`.
        self._prefix_counts: dict[int, int] = {}
        self._prefixes: tuple[int, ...] = ()
        # subject -> its registry lookup keys for the current `_prefixes`.
        self._keys: dict[str, tuple[str, ...]] = {}

    def _count_prefix(self, pattern: str, delta: int) -> None:
        # Caller holds `_lock`; `pattern` gained or lost its registry bucket.
        if pattern == "*" or not pattern.endswith(".*"):
            return
        length = len(pattern) - 1
        counts = self._prefix_counts
        count = counts.get(length, 0) + delta
        if count:
            counts[length] = count
        else:
            del counts[length]
        self._prefixes = tuple(sorted(counts, reverse=True))
        self._keys.clear()

    def _drop_subscription(
        self,
        subscription: RelaySubscription[T],
        *,
        expected_generation: int | None = None,
    ) -> None:
        # Invalidate inbox and remove from the registry under `self._lock` so a
        # concurrent re-entry on another loop cannot interleave between checking
        # the generation and removing `subscription` from `self._subs`.
        with self._lock:
            detached, waiter, loop = subscription._detach_inbox_locked(
                expected_generation
            )
            if not detached:
                return
            for pattern in subscription.patterns:
                subs = self._subs.get(pattern)
                if subs is None:
                    continue
                subs.pop(subscription, None)
                self._snapshots.pop(pattern, None)
                if not subs:
                    # Drop empty buckets so the registry doesn't accumulate dead keys.
                    del self._subs[pattern]
                    self._count_prefix(pattern, -1)
        subscription._cancel_waiter(waiter, loop)

    def publish(self, subject: str, data: T) -> None:
        """Deliver `(subject, data)` to every subscriber whose pattern matches.

        Thread-safe from any OS thread. Delivery runs after the subscriber
        snapshot is taken, so `Relay._lock` is not held while `Future.set_result`
        runs. A same-loop delivery does hold that subscription's `_inbox_lock`
        for the `set_result` call; it only schedules the waiter's callbacks on
        the loop, so no other code runs under the lock. Does not await
        subscribers.
        """
        if not subject:
            raise StarioError("publish subject must be non-empty")
        if "*" in subject:
            raise StarioError(
                "publish subject must be exact; wildcards are only for subscribe()",
            )
        if not _valid_subject(subject):
            raise StarioError("publish subject segments must be non-empty")

        if not self._subs:
            return

        msg: Msg[T] = (subject, data)

        # Detect the caller's loop once (None when publishing from a plain thread).
        # Subscribers on this same loop can be delivered inline; subscribers on other
        # loops must be scheduled onto their loop with call_soon_threadsafe.
        try:
            caller_loop = get_running_loop()
        except RuntimeError:
            caller_loop = None

        # Snapshot matching subscriber tuples under the lock, then scan and
        # deliver outside it so set_result / call_soon_threadsafe / is_closed
        # never run while lock is held.
        buckets: list[tuple[RelaySubscription[T], ...]] = []
        with self._lock:
            if not self._prefixes:
                keys: tuple[str, ...] = (subject, "*")
            else:
                cached = self._keys.get(subject)
                if cached is None:
                    cached = _matching_patterns(subject, self._prefixes)
                    if len(subject) <= _KEYS_CACHE_CHARS:
                        if len(self._keys) >= _KEYS_CACHE_SIZE:
                            self._keys.clear()
                        self._keys[subject] = cached
                keys = cached
            for pattern in keys:
                subs = self._subs.get(pattern)
                if not subs:
                    continue
                snap = self._snapshots.get(pattern)
                if snap is None:
                    snap = tuple(subs)
                    self._snapshots[pattern] = snap
                buckets.append(snap)

        if not buckets:
            return

        deferred: list[tuple[RelaySubscription[T], int, AbstractEventLoop]] | None = (
            None
        )
        dead: list[tuple[RelaySubscription[T], int]] | None = None

        # Patterns are de-duplicated at subscribe time, so each subscription
        # matches at most one bucket — no per-subject de-dup needed.
        for snap in buckets:
            for subscription in snap:
                # Inbox fields (active/loop/generation) are guarded by
                # _inbox_lock, not _lock. Reading them here is a lock-free
                # snapshot; _deliver/_enqueue/_drop re-validate under _inbox_lock,
                # so a stale read only skips, or harmlessly checks, one entry.
                if not subscription.active:
                    continue
                generation = subscription.generation
                loop = subscription.loop
                if loop is None:
                    continue
                if loop is caller_loop:
                    subscription._deliver(msg, generation)
                elif loop.is_closed():
                    if dead is None:
                        dead = []
                    dead.append((subscription, generation))
                else:
                    if deferred is None:
                        deferred = []
                    deferred.append((subscription, generation, loop))

        # Subscribers whose loop has closed are unreachable — reap them.
        if dead is not None:
            for subscription, generation in dead:
                self._drop_subscription(subscription, expected_generation=generation)

        # Cross-loop subscribers: buffer here, hop onto the owning loop only
        # when a blocked receive() needs waking (one hop per burst, not per
        # message).
        if deferred is not None:
            for subscription, generation, loop in deferred:
                if loop.is_closed():
                    self._drop_subscription(
                        subscription, expected_generation=generation
                    )
                    continue
                if not subscription._enqueue(msg, generation):
                    continue
                try:
                    loop.call_soon_threadsafe(subscription._wake, generation)
                except RuntimeError:
                    # Lost a race with loop shutdown; only swallow the closed-loop case.
                    if not loop.is_closed():
                        raise
                    self._drop_subscription(
                        subscription, expected_generation=generation
                    )

    def subscribe(
        self,
        *patterns: str,
        maxsize: int | None = None,
        latest: bool = False,
    ) -> RelaySubscription[T]:
        """Subscribe to one or more patterns.

        Overlapping patterns are merged — each matching publish delivers at most once.

        The returned handle buffers nothing until entered with `async with`; do not
        use `async for` on the bare return value. Its inbox is unbounded by
        default: a consumer that falls behind a fast publisher grows memory
        without limit. Two opt-in bounds change that:

        - `maxsize=N` caps buffered messages; when full, the oldest buffered
          message is dropped for the new one.
        - `latest=True` keeps only the newest message per subject; a new
          message for a buffered subject replaces it (and moves it to the
          end). With `maxsize` the cap counts distinct subjects.

        Dropped and replaced messages count in `sub.dropped`. Use a broker
        (NATS, Redis) when you need real backpressure.
        """
        if not patterns:
            raise StarioError(
                "subscribe() requires at least one pattern",
                example='relay.subscribe("room.*")',
            )
        if maxsize is not None and maxsize < 1:
            raise StarioError(
                "subscribe(maxsize=) must be at least 1",
                context={"maxsize": maxsize},
            )

        return RelaySubscription(
            self,
            _deduplicate_patterns(tuple(patterns)),
            maxsize=maxsize,
            latest=latest,
        )


__all__ = ["Relay", "RelaySubscription"]
