# Cython HTTP core

HTTP/1 is [llhttp](https://github.com/nodejs/llhttp); HTTP/2 is nghttp2.
Both live in one `HttpProtocol` and share `RequestExchange` in
`src/stario_cython`. `serve()` is the only server entry point; uvloop is
optional (`uvloop.run(serve(bootstrap))`). The free-threaded runtime
(`STARIO_THREADS`, `SO_REUSEPORT`, CPU pinning):
[`docs/free-threading.md`](docs/free-threading.md).

Building needs `pkg-config`, nghttp2 1.68.1+ (older distro builds that carry
the security backports: set `STARIO_ALLOW_OLD_NGHTTP2=1`), Brotli with the
CVE-2026-111497 fix (1.0.10+, 1.1.1+, or 1.2.1+; `STARIO_ALLOW_OLD_BROTLI=1`
only when the distro backports that fix without a version bump), and zstd
development packages (`libnghttp2-dev libbrotli-dev libzstd-dev` on
Debian/Ubuntu, `brew install pkg-config nghttp2 brotli zstd` on macOS).
On Windows, `scripts/build-native-deps.ps1` (PowerShell 7, `git` on PATH,
network access for vcpkg's downloads) builds nghttp2, Brotli, zstd, zlib,
and pkgconf with vcpkg pinned to one commit, as static libraries on the
dynamic CRT, and prints the `$env:PKG_CONFIG` and `$env:PKG_CONFIG_PATH`
assignments `setup.py` reads; the extension build then needs MSVC (Visual
Studio Build Tools). Windows wheels bundle nghttp2 1.71.0 from that pin;
Linux and macOS wheels bundle 1.70.0 from `build-native-deps.sh`.
`PKG_CONFIG` names the pkg-config binary on every platform.
`scripts/build-native-deps.sh` always builds Brotli 1.2.1 (pass `brotli`
to build only that library). Gzip links system zlib (`-lz`; on Windows,
vcpkg's static zlib). Published
wheels bundle nghttp2, Brotli 1.2.1, and zstd. Python `CompressionConfig` /
`Files` use the same libs through `stario_cython.codecs`.

```bash
uv sync --all-extras          # editable install; compiles the extensions
cd examples/hello-world && uv run python -m main   # serve the smallest example
```

After editing a `.pyx` / `.pxd` / `.pxi` / `vendor/*.c`, rebuild in place
with `uv run python setup.py build_ext --inplace`.

`STARIO_PGO=1` makes a profile-guided build (GCC only; Linux wheels are
built this way): `setup.py` compiles the extensions instrumented, runs
`scripts/pgo_train.py` against them, and compiles again with the recorded
branch profile. It doubles the build time and adds about two minutes of
training. With another compiler, or if training fails, the build goes on
without a profile; `STARIO_PGO=require` (what the wheel build sets) fails
instead, so a wheel cannot lose its profile unnoticed and a training run
that crashes stops the release. Branch counts differ from run to run, so
two PGO builds of one commit are not byte-identical.

The training run is both in-process benchmarks: `inproc.py` (the fast
paths) and `inproc_paths.py` (query, cookies, headers, a real route table,
misses and redirects, uploads, forms, streamed responses, assets,
escaping-heavy and `@baked` pages, HTTP/2 uploads and multiplexing).
Measured against a plain build, best of four interleaved rounds:

| | profile from `inproc.py` only | profile from both |
| --- | ---: | ---: |
| `inproc.py` cases (geometric mean) | -8% | -6% to -10% |
| `inproc_paths.py` cases (geometric mean) | -9% | -13% |
| plaintext | -15% | -16% |
| `GET /user/{id}` | -13% | -12% |
| 50-row HTML page | -7% | -6% |
| HTTP/2 plaintext | -10% | -16% |
| slowest case against plain | +2% | +3% |

The first column is the check for over-fitting: a profile that never saw
the second benchmark still made its 28 cases 9% faster and none slower,
because they share the parser, the header code and the writer with the
trained paths. Training on both gains a little more there and loses
nothing measurable on the fast paths. These are in-process numbers: over a
socket the framework is a tenth to a fifth of a small request, so expect a
few percent end to end. When a new kind of request path is added, add a
case to `inproc_paths.py` so the profile covers it.

The training also runs `benchmarks/client/inproc.py`:
the client on `AppTransport` over HTTP/1.1 and HTTP/2 (JSON, a 50 KiB page,
a streamed body, gzip, Brotli and zstd bodies, server-sent events) and the
network `Transport` over loopback, cleartext and TLS. The whole training
run takes about 20 seconds on an M1. Measured on macOS with Homebrew GCC 16
(PGO needs GCC; on macOS set `CC=gcc-16 LDSHARED="gcc-16 -bundle -undefined
dynamic_lookup"`), best of four or five interleaved rounds:

| | profile without the client | profile with the client |
| --- | ---: | ---: |
| client cases against a plain build, 28 cases (geometric mean) | -1.3% | -2.9% |
| best client case against a plain build | -4.5% | -7.7% (HTTP/2 page over loopback) |
| worst client case against a plain build | +0.6% | 0.0% |
| server cases against the profile without the client | | -2.4% to +2.2% |

A plain build was 5% to 13% slower than either profile on the steady
server cases.

The client gains less than the server because most of a client call is
Python (the pool, the deadlines, `Response`) and asyncio. The server cases
did not move beyond the noise when the client was added to the training.

```bash
STARIO_PGO=1 uv run python setup.py build_ext --inplace --force
```

Every non-MSVC build passes `-fstack-protector` and `-D_FORTIFY_SOURCE=2`,
and links with full RELRO and a non-executable stack on Linux, whether or
not the interpreter's own flags carry them. On Linux it adds
`-fstack-clash-protection` and, on x86-64, `-fcf-protection=full` (CET
markers), each only if the compiler accepts it; neither cost anything
measurable. `-DNDEBUG` is passed too: the interpreter's CFLAGS carry it,
but a `CFLAGS` variable in the environment replaces those, and the
CPython inline helpers would then keep their asserts.
`-fvisibility=hidden` leaves `PyInit_*` as the only exported symbol, so
calls into llhttp and `compression_buf.c` skip the PLT and no other
library can interpose them: 2-5% off small in-process requests, 1% smaller.

Measured and left out (best of four or more interleaved rounds, one
pinned CPU on a shared machine, so differences under ~3% are noise):

- `-fstack-protector-strong`: guards most Cython functions (any
  address-taken local) and cost 5% on a plaintext request.
- `-D_FORTIFY_SOURCE=3` (+4-9% on small requests) and
  `-ftrivial-auto-var-init=zero` (+3-8%).
- `-flto`: no measurable change; each extension is one large Cython
  translation unit plus a little vendored C.
- `-fomit-frame-pointer`: no gain (small requests measured slower); the
  frame pointers the interpreter's CFLAGS ask for stay.
- `-msse4.2` (the protocol module had it through 5.8.1): wheels
  target the x86-64 baseline, and SSE 4.2 code is SIGILL on CPUs and VMs
  without it. llhttp's SSE 4.2 header-value scan saves about 45 ns of
  500 on a 600-byte browser request (parser alone), under 1% end to end,
  and nothing on small requests. Bringing it back needs runtime dispatch
  (a second, SSE 4.2 build of `llhttp.c` chosen by CPUID), not a global
  flag. aarch64 keeps llhttp's NEON scan, which is baseline there.
- `CYTHON_CLINE_IN_TRACEBACK=0`: already Cython 3's default.

The build leaves out debug info (`-g0`, and `-s` on Linux), so a wheel
stays small. To debug the extensions with `gdb` or `perf`, rebuild with
`STARIO_DEBUG_BUILD=1 uv run python setup.py build_ext --inplace`.

Direct TLS: `STARIO_SSL_CERTFILE` / `STARIO_SSL_KEYFILE` (or
`ServerConfig(ssl=…)`). ALPN advertises `h2` then `http/1.1`.
`STARIO_HOST` and `STARIO_PORT` set the bind address.

On glibc, the first `HttpProtocol` sets `M_MMAP_THRESHOLD` and
`M_TRIM_THRESHOLD` to 64 MiB for the whole process: request bodies,
compressor scratch, and compressed output between 128 KiB and 64 MiB stay on
the heap instead of costing an `mmap` / `munmap` each, and the heap is not
trimmed after every large response. The trim threshold is per malloc arena
(one per thread that allocates), so a process with N worker threads can
retain up to about N × 64 MiB of freed memory. `STARIO_MALLOC_TUNE=0` leaves
the allocator alone.

## Files

| File | Holds |
| --- | --- |
| `protocol.pyx` | `HttpProtocol`: socket, llhttp / nghttp2 session, pause/resume, pipeline queue, timeouts. `Connections`: one loop's registry with the C timeout sweep |
| `exchange.pyx` | `RequestExchange` (arena, upload body, response writer, HTTP/2 stream), `Request`, `RequestHeaders`, `RequestHandle` (`c` / `w`), the thread-local spare list; the process-wide immortal helpers (`freeze`, `freeze_owned`, `new_shared`, `freeze_code`, the `Shared` metaclass, `FREE_THREADED`) |
| `path.pxi` | Request-target scan, percent decoding, canonical 308 path, host parsing |
| `query.pxi` | `ParsedQuery` |
| `cookies.pxi` | `ParsedCookies` |
| `headers.pxi` | `Headers` (response, `w.headers`), name interning, the header-name (tchar) table the client shares |
| `router.pxi` | `CRouter` trie compiled from the Python `Router` |
| `client.pyx` | The client side (`stario.http.client` drives it): `ClientProtocol` (HTTP/1.1 request writer and llhttp response parser), `H2Connection` / `H2Stream` (nghttp2 client session), `Deadline`, and `EventReader` (server-sent events for `iter_events`) |
| `codecs.pyx` | Brotli / zstd / gzip for Python callers (`Assets`, `Files`), and `xxh64` (asset fingerprints) |
| `xxh64.py` | Deprecated: 5.9's `stario_cython.xxh64` path. It returns `codecs.xxh64` with a warning and goes in 6.0 |
| `markup.pyx` | `Tag.__call__` (element builder), the render walk, `escape_text` / `escape_attribute_value`; `stario.markup` re-exports them |
| `vendor/compression_buf.c` | Encoder pools (thread-local), one-shot Brotli, decoders |
| `vendor/stario_immortal.h` | Immortal objects on free-threaded builds (`stario_immortalize`, `stario_immortalize_owned`, `stario_shared_str`): the one copy that `exchange`, `markup` and `client` include |

## Request path

1. `data_received` / `buffer_updated` feed llhttp (or nghttp2) in C.
2. Header callbacks copy into the exchange arena; hot headers (Host, Cookie,
   Content-Length, Accept-Encoding, Expect, Connection) are indexed as they
   land.
3. `_bind_request` classifies the target: origin-form routes; `OPTIONS *` is
   204; absolute-form uses the URI authority as host; a bad escape, `#`, a
   decoded control byte, invalid UTF-8, or a NUL in the path **or the query**
   is 400; dot segments and a trailing slash are 308. Nothing is decoded yet.
4. `_dispatch` starts the handler Task (eager) or queues it behind the
   in-flight pipelined response. Bodies ≤ 256 KiB with a Content-Length
   complete before dispatch, so `body()` is already bytes.
5. `_start_exchange_inner` walks the compiled trie from the raw path, builds
   `Match` in C, and runs `handler(c, w)`. The trie compiles on the first
   lookup after a registration, not on every `app.add`. A loop with a task
   factory set gets `loop.create_task`; the default builds the Task directly.
6. `respond()` / `end()` free the connection via `response_completed`; the
   Task may outlive the response and joins `app.tasks` (bound once per
   connection) only if it did not finish eagerly.

## Class ownership

Three objects, no overlapping duties:

| Object | Owns | Lifetime |
| --- | --- | --- |
| `HttpProtocol` (`Connection`) | Socket, llhttp/nghttp2 session, pause/resume, pipeline queue, timeouts, one idle exchange | One TCP/TLS connection |
| `RequestExchange` | Keep-alive, Accept-Encoding, Expect, HEAD, arena, body, writer, H2 stream | One request; pooled on the connection then this thread |
| `RequestHandle` | Handler `c` / `w` (one object) | One dispatch; finished when the exchange recycles |

Keep-alive is set on the exchange at HTTP/1 headers-complete. Recycle
resets it (`_clear_request_binding`), so a 413/431 drain that still needs
the value snapshots it *before* `handler_finished()`. Encoding, Expect, and
HEAD stay on the exchange for the whole request; the protocol does not keep
a second copy.

Recycle uniqueness uses `PyUnstable_Object_IsUniquelyReferenced` on 3.14+
(else `Py_REFCNT == 1`) and a thread-local retained-copy counter. Do not
put a process-global increment on that path.

## Request lifetime and paths

- **Handle per dispatch.** The exchange (arena, buffers, compressors) is
  pooled; `c` / `w` is a small `RequestHandle` created per dispatch (one
  object for both). When the exchange recycles, the handle is finished:
  writes raise, `end()`/`abort()` no-op, reads still describe its request.
  Recycle checks uniqueness: if user code still holds the handle,
  `c.req`, or its header view, those take a private copy of the arena; if
  not, the handle and view are reused for the next request (no one can tell).
  `tests/cython/test_request_lifetime.py` pins that plain HTTP/1, pipelined,
  and HTTP/2 requests never take the copy path.
- **Paths.** The router gets the raw path, splits on `/`, and decodes each
  segment (no `str` for ASCII paths without `%`). `scan_request_path` does the
  RFC 3986 checks once in C: 400 for bad escapes / invalid UTF-8 / decoded
  controls / `#`; 308 for dot segments and trailing slashes. `query_has_nul`
  rejects `%00` in the query the same way. Invalid targets are answered in
  order through the exchange, so HTTP/1 keep-alive survives and HTTP/2 fails
  only that stream. `OPTIONS *` is 204; absolute-form uses the URI authority
  as the host.
- **Cost.** The handle and path checks cost about +525 instructions per
  keep-alive `GET /plaintext` in-process (callgrind). The hot-path cuts below
  more than pay for it: versus `ca93709` (before any of this), plaintext is
  14,580 → 13,498 instructions per request and `GET /user/{id}` 30,390 →
  25,868.

## Hot-path cuts

- `Match(pattern, params)` is built in C (allocate + slot fill + mappingproxy)
  instead of running `Match.__init__` in Python (~290 ns per param hit).
- All 100–599 status lines are prebuilt (was an `HTTPStatus` lookup per
  response for anything but ten codes).
- Route methods are interned at compile time and looked up with
  `PyDict_GetItem`; `Task(...)` gets a per-connection kwargs dict; transport
  `is_closing` / `writelines` and `Task.done` are bound once; `app.tasks` is
  bound once per connection (no `threading.local` lookup per request).
- The connection interface the exchange calls is `cdef` (no Python-override
  check per call); `get_buffer` / `buffer_updated` call C directly.
- `c.req.body()` on a body that is already complete (≤ 256 KiB with a
  Content-Length) returns the bytes without awaiting a second coroutine
  (`RequestExchange.c_read_now`).
- HTTP/2 DATA frames up to 4 KiB are copied into the outbound scratch with
  their header, so a small response is one `write` of one bytes object;
  bigger frames still go out as a zero-copy memoryview.
- `w.drain()`: write backpressure (transport `pause_writing`, HTTP/2 stream
  window). Used by `Files` / `Assets`.
- A complete Brotli body (`respond()`) uses the one-shot
  `BrotliEncoderCompress` into a thread-local scratch buffer. Brotli has no
  encoder reset, so the stream encoder was created and destroyed per
  response; streams (`write()`) still use it. zstd and gzip reset in place.

## Ordering, backpressure, drain

- A connection-closing protocol error behind in-flight pipelined requests is
  deferred: parsing stops, earlier responses go out, then the error and close.
  Only the failing request gets `w.server_closed`; the earlier ones are
  answered normally. A handler that returns without a response after a
  server close is a quiet end (span `request.server_closed`), not an error.
  Keep-alive 413/431 go through `_dispatch` like any request.
- An unread HTTP/1 body (Go's `maxPostHandlerReadBytes`): a response head
  says `Connection: close` when more than 256 KiB (`SMALL_BODY`) of the
  body is unsent, a chunked body is unfinished and unread, or a read of it
  failed. As in Go, the handler can still read the body after that head:
  the lingering close starts when the handler returns. On a kept
  connection at most 256 KiB more is drained after the handler returns
  (wire bytes, chunk framing included), within one deadline
  (`TIMEOUT_DRAIN`: `keep_alive_timeout`, or `body_timeout` when that is
  off) that drained bytes do not move. `handler_finished` arms it through
  `h1_drain_started` when the drain begins, replacing the idle deadline of
  the response, so a client that sends nothing more still meets it. Chunked bodies follow Go's
  CVE-2023-39326 rule: 16 bytes of framing plus twice the data per chunk,
  at most 16 KiB of excess (llhttp pauses at each chunk-size line so the
  framing is measured on the wire). The head also says `close` while the app drains, and
  `keep-alive` to an HTTP/1.0 keep-alive request when the length is known
  (`RequestExchange._h1_connection_field`, off the fast path). Chunked
  trailers share the head's `max_header_bytes` budget, in wire bytes
  (whitespace and line breaks between spans count): past it, 431 and
  close, or only the close once a response has started. The head itself
  is counted by spans (plus 32 per field), and also measured on the wire
  from the request target (`h1_head_start`): whitespace before a value is
  in no span. Over `max_header_bytes` on the wire it is an over-long head
  (keep-alive 431 when it can be); over it by `HEAD_WIRE_ALLOWANCE`
  (16 KiB), 431 and close at once, checked at each header span and after
  each read (`_check_head_pending`), so neither a padded head nor an
  endless line is read to its end. On the fast path this is one subtract
  and compare per header span. The extensions of
  one chunk-size line may take 16 KiB (`MAX_CHUNK_EXTENSIONS`): past it,
  400 and close.
- Body backpressure: HTTP/1 pauses the socket (bodies not yet read pause after
  64 KiB once the handler started); HTTP/2 withholds per-stream WINDOW_UPDATE
  (bounded by the 1 MiB stream window) and never pauses the socket.
- A client that leaves (HTTP/2 stream reset, or the connection lost) is a
  signal: `RequestExchange.c_client_gone` sets `_client_gone`, which
  `c.disconnected` (the same property as `w.disconnected`) reads, wakes the
  disconnect waits, and makes writes no-ops. The handler task is not
  cancelled, and the exchange recycles only after it ends (`handler_done`).
  `h2_abandoned_handlers` holds the handlers of reset streams, at most
  `H2_ABANDONED_MAX` (64); a reset past it cancels the oldest. No stream is
  refused for them. When the connection closes they are cancelled
  `H2_ABANDONED_AFTER_CLOSE` (5 s) later by an `_AbandonedAfterClose` entry
  on the loop's tick, and the idle timeout waits while any run.
- One rule for writes to a client that left, as in Go's net/http:
  `write()`, `drain()`, `respond()`, `end()` and `write_headers()` do
  nothing and never raise, on both protocols, in any task, until the
  request finishes (then the handle is finished, see above).
  The check is the `_client_gone or _t_is_closing()` test the write path
  already makes; there is no clock read and no task compare. `w.drain()` to
  a gone client yields to the event loop once, so a `write(); await
  drain()` loop that never checks cannot hold the loop. Only a body read
  raises `ClientDisconnected`.
- `close_if_idle()` on HTTP/2 sends GOAWAY(last processed stream); the socket
  closes when `nghttp2_session_want_read/write` both return 0.

## Timeouts

Header, idle, body-stall, write-stall, lingering close, and the HTTP/2
GOAWAY grace share **one** cleanup: `Connections` (one per loop) ticks
from a single `loop.call_later` handle while it holds a connection with
timeouts: one `loop.time()`, then one C walk over its live list comparing
stored deadlines. No Task, no per-request `TimerHandle`, no `call_later`
per chunk, and no wakeup while idle. The same object serves the `Date`
header from a per-second cache (one coarse wall-clock read per response,
reformatted in C only when the second changed; `pin_date()` fixes it for
tests).

| | |
| --- | --- |
| Header | 5s, while headers or a deferred small body are still arriving |
| Idle | 5s, only when the connection is idle |
| Body stall | 30s, generation counter on the exchange |
| Lingering close | 2s after the FIN, then the socket closes |
| GOAWAY grace | 1s for the shutdown PING ACK, then the final GOAWAY |
| Pipeline cap | 8 |
| Tests | `Connections(sweep_interval=0.05, date=...)`, or `sweep(now)` driven by the test; `tests/cython` runs on `stario.testing.VirtualTimeLoop`, so timers fire in virtual time |
| Off | `HttpProtocol(timeout_cleanup="off")` (the test client): no tick, and a lingering close closes at once |

A deadline is stored as `0.0` when armed and filled with `now + timeout` on
the next sweep, so an effective timeout is `T` to `T + 1s`. That trade keeps
`loop.time()` off the keep-alive path.

## Missing / not doing (on purpose)

`App` and `Router` stay Python; `find_handler` runs on the `CRouter` trie
compiled from them. Do not revive:

- a dual Cython App/Router
- a contiguous serializer
- pooled `asyncio.Event`
- static / pre-serialized handlers
- pooled / reset `Request` objects
- a second server entry point (`python -m stario_cython` was ~12% slower
  than `stario serve` on the same protocol and was removed)

picohttpparser is not the H1 parser: parser-only it is ~2.5–3.3× llhttp,
but end-to-end GET was even and a tiny JSON POST was slower.

nghttp2's `nghttp2_ssize` API (`nghttp2_session_mem_send2`, `mem_recv2`,
`nghttp2_data_provider2`, 1.60+) is not used on purpose. It only swaps
`ssize_t` for `ptrdiff_t` (a C-standard type whose range covers nghttp2's
error codes): no security or performance change, and the `ssize_t` API is
deprecated but kept. Migrating would break `STARIO_ALLOW_OLD_NGHTTP2=1`
source builds on distros that ship 1.59 (Ubuntu 24.04). Revisit when
nghttp2 announces removal. MSVC has no `ssize_t`, so `nghttp2.pxd`
defines it from `SSIZE_T` before including `nghttp2.h`.
