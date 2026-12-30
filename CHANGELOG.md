# Changelog

All notable changes to Stario are documented in this file.

The format is inspired by [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## Unreleased

## 6.0.1 - 2026-12-30

### Fixed

- **`RequestExchange.stream()` abort-after-yield and `max_chunk` handling**:
  abort checks now run after `yield` on incomplete uploads so disconnects and
  oversize bodies with EOF no longer silently truncate or bypass 413, while
  already-complete uploads finish cleanly even if the peer disconnects
  afterward (matching `body()`). `Request.stream(max_chunk=...)` and
  `RequestExchange.stream(max_chunk=...)` now slice pre-buffered/cached
  bodies consistently, validate `max_chunk` cleanly (including `bool` and
  overflowing integers), and yield nothing on empty bodies.
- **Async HTTP/2 `HEAD` with `w.write_headers()`**: marked `HEAD` responses
  complete before calling `h2_write_headers()` (which sends `END_STREAM`
  synchronously when outside `h2_in_recv`), fixing false abandoned-stream
  accounting and `GOAWAY (ENHANCE_YOUR_CALM)` after 101 requests (including
  `Files`).
- **HTTP/1.1 chunked framing credit**: saturated `chunk_len` before
  computing `h1_credit` to eliminate signed 64-bit integer overflow UB on
  crafted chunk-size headers.
- **`Connection: close` handling across HTTP/1.0 and HTTP/1.1**: HTTP/1.0
  `Connection: keep-alive, close` (and `close, keep-alive`) now honors
  `close` on both server (`HttpProtocol`) and client (`ClientProtocol`).
  HTTP/1.1 response `Connection` token lists (e.g. `x-custom, close`) and
  multiple `Connection` headers now close the connection and drop pipelined
  follow-ups.
- **Parameterized host routing**: rejected leading/trailing dots and empty
  labels (`..`) in the host trie so hosts like `.api.example.com` cannot
  bypass exact-host routes or match wildcard/catchall host routes with empty
  or dotted parameters.
- **`Headers(raw_header_data)` validation and duplicate preservation**:
  validated header names and values in the `Headers(...)` constructor (fixing
  CRLF injection via constructor + `merge()`) and preserved duplicate headers
  when constructing `Headers` from `Headers` or `RequestHeaders`.
- **`ParsedCookies` and `ParsedQuery` edge cases**: `ParsedCookies.get()` now
  uses zero-copy PEP 393 lookup matching `as_dict()` for cookie names past
  256 bytes (and ignores overridden `str.__len__`). `ParsedQuery` now raises
  `TypeError` on non-`bytes` input instead of swallowing it under `noexcept`,
  and treats lone-surrogate lookup keys as misses instead of raising
  `UnicodeEncodeError`.
- **`http_date()`**: replaced `gmtime_r`/`gmtime_s` + `snprintf` with a pure-C
  proleptic Gregorian formatter bounded to RFC 9110 4-digit years `0000..9999`,
  fixing signed 32-bit year overflow UB and Windows UCRT negative/post-3000
  timestamp failures.
- **`Accept-Encoding` negotiation**: `Assets` and `Files` now combine
  multiple `Accept-Encoding` header fields consistently with dynamic
  responses. `negotiate_content_encoding()` and `parse_accept_encoding()`
  share one strict RFC 9110 §12.4.2 C parser, fixing non-Latin-1
  `UnicodeEncodeError`, rejecting `int` inputs, propagating `__eq__`
  exceptions, and eliminating drift between fast and custom preference paths.
- **Server lifecycle and `ringloop` compatibility**: switched to
  `loop.add_signal_handler()` with `pthread_sigmask`-guarded teardown,
  `OSError` fallback, and `previous is None` guards; called
  `server.abort_clients()` on shutdown for stalled TLS handshakes; passed
  `backlog` consistently for pre-bound sockets and guarded `socket.AF_UNIX`
  in `_create_listener()`, `_probe_unix_reuseport()`, and
  `_bind_unix_reuseport()` (fixing Windows `AttributeError`); preserved
  `ringloop`
  `backend` across worker threads (including subclasses); unified
  `loop_connections()` / `bind_loop_connections()` with support for `None`
  attributes, slotted loops, and non-weakrefable loops; and recorded
  `server.shutdown.stuck_workers` on shutdown spans.
- **Free-threaded Python (`3.14t` / `3.15t`) and telemetry**: restored the
  Python 3.15t non-unique immortality fallback in `stario_immortal.h`,
  immortalized hot-path singletons (`_NOOP_SPAN`, `_NOOP_SPAN_ID`,
  `NOOP_TRACER`, `EMPTY_ROUTE`, `_NF_HIT`, `sharing._mark`) and Cython module
  functions (guarded by `STARIO_FREE_THREADED`), and fixed shutdown/render
  races in `JsonTracer` (`_running` checked atomically under `_pending_lock`,
  `create()` rejects new spans once shutdown starts, and re-entry resets
  `_wake`/`_stop_requested` before enabling `_running`) and `TTYTracer`
  (orphan-child history rendering inside `_lock`).
- **Response charset lookup on Python 3.15**: rejected non-ASCII `charset`
  names before `codecs.lookup()`, avoiding Python 3.15's
  `DeprecationWarning`.

### Changed & Performance

- Consolidated `http_date`, `content_type_is_compressible`,
  `parse_accept_encoding`, and `negotiate_content_encoding` in C, removing
  redundant Python caches/locks and duplicated formatters (including
  `stario.testing.client`).
- Cut allocations and removed dead code across `Headers`, `RequestHeaders`,
  `ParsedCookies`, `path.pxi`, `protocol.pyx` (dropped redundant
  `_req_connection_close`), `query.pxi`, `app.py`, `client.pyx`, and
  `datastar/format.py`; removed dead `stario_immortalize()` calls in
  `_freeze()` and updated its docstring.
- Updated `benchmarks/server/` and `docs/free-threading.md` from `loopyloop`
  to `ringloop` with interleaved A/B benchmark support and target-gating fixes.

## 6.0.0 - 2026-12-23

Stario 6.0 removes all deprecated 5.x compatibility shims, hardens Cython and
Python runtime invariants, cuts import memory and native binary linking, and
speeds up server, SSE, and HTTP client hot paths.

### Breaking changes

- **Python 3.14+ baseline (`>=3.14`)**: dropped Python 3.12 and 3.13 support,
  removed pre-3.14 C/Python compatibility shims, and expanded CI and wheel
  matrices to Python 3.14, 3.14t, 3.15, and 3.15t.
- **Removed `SqliteTracer`** (`stario.telemetry.sqlite`, `STARIO_TRACER=sqlite`).
  Use `JsonTracer` (`STARIO_TRACER=json`, `STARIO_TRACERS_JSON=<path>`).
- **Removed legacy `stario.json` codec API**: `JsonCodec`, `StdlibJsonCodec`,
  `JsonDefault`, single-argument `set_codec(codec)`, and the `default=` keyword
  on `dumps`/`dumps_bytes`. Use `set_codec(encode, decode)`.
- **Removed deprecated Datastar 5.8 shims**: `data.signal()`, `expression=`,
  `target=`, positional `queries=` on `at.*`, `retry_interval_ms` /
  `retry_max_wait_ms`, numeric/tuple durations, `stario.debug`, and
  `stario.datastar._legacy`. `payload=` dicts always encode values as data
  literals; passing `include=`/`exclude=` with `payload=` raises `StarioError`.
- **Plain `str` HTML is rejected**: `w.html(str)` and `SSE.patch_elements(str)`
  raise `StarioError` instead of warning. Pass an element, `SafeString`, or
  `bytes`.
- **Removed `TestStreamResponse.iter_events(rules=...)`**: `TestStreamResponse.iter_events()`
  now always parses server-sent events using WHATWG rules (matching
  `Response.iter_events()` and `TestResponse.iter_events()`), with no `rules=`
  argument or 5.9 fallback.
- **Removed 5.9 `stario.testing` shim modules** (`cookies`, `encode`, `request`,
  `types`, `wire`, `_events59`), `stario_cython.xxh64` (use
  `stario_cython.codecs.xxh64`), and 5.x `TestClient` compatibility hooks in
  production `Client`/`Response`/`AppTransport`. `TestClient` now matches
  `Client` on decoded headers (`response.decoded_from` carries the codec while
  `Content-Encoding`/`Content-Length` are removed), redirect hop slurping,
  close grace, and `timeout=None` meaning no timeout.
- **Explicit middleware grouping (`app.use(*mw)` + `with app.group(*mw):`)**:
  `app.use()` is now global-only (no path prefix parameter) and returns `self`;
  use `with app.group(*mw):` to apply middleware to explicit route blocks.
  `app.not_found()` and `app.method_not_allowed()` inherit middleware from
  active `with app.group(*mw):` blocks (in addition to global `app.use()`).
  Added `app.routes() -> tuple[RouteEntry, ...]` and read-only
  `app.middleware -> tuple[Middleware, ...]` for introspection.
- **Typed per-request state (`StateKey[T]`)**: removed untyped
  `c.state: dict[str, Any]` in favor of identity-keyed `c.get(key, default)`,
  `c.set(key, value)`, `c.require(key)`, and `c.delete(key)`. `StateKey`
  instances are immutable and `RequestHandle` rejects non-`StateKey` keys at
  runtime.
- **Strict RFC 8259 JSON & `read_json(c.req, Schema)`**: default `loads()`
  rejects `NaN`, `Infinity`, and `-Infinity` with `ValueError`. Added
  `read_json(req, schema=None, *, max_size=None)` raising `RequestBodyError`
  (415/413/408/400), and added `Literal[...]` + finite `float` validation to
  both `read_json` and `read_signals`, including `NotRequired`/`Required` under
  PEP 563 (`from __future__ import annotations`) and PEP 695 `type` aliases.
- **Direct peer IP (`c.req.peer: str`)**: added normalized peer IP string on
  `Request` (`""` on Unix sockets and in-memory transports; IPv4-mapped IPv6
  addresses such as `::ffff:127.0.0.1` unwrapped to IPv4; never rewritten
  from `X-Forwarded-*`). Added `peer: str = ""` to `AppTransport` and
  `TestClient` (validated up front and normalized through the production
  protocol path) for testing peer-IP logic.
- **Fail-fast cookies and threaded server config**: `set_cookie()` and
  `SignedCookie` raise `StarioError` when `samesite="none"` without explicit
  `secure=True` and reject `bool` for `max_age`; `Server` raises `StarioError`
  when `threads > 1` lacks `SO_REUSEPORT` instead of silently falling back to 1.
- **Collapsed duplicate API paths & tightened public facades**: removed
  `RedirectException` (use `w.redirect()`), changed `w.redirect(url, status=303)`
  default from `307` to `303`, removed `stario.markup.data` and
  `stario.markup.aria` (pass flat dicts like `{"aria-expanded": "false"}` or use
  `stario.markup.attributes.prefixed` / `stario.datastar.data`), removed legacy
  alias `stario.markup.types.HtmlElementTuple`, dropped `string_literal` from
  `stario.datastar.__all__` (`literal()` is the public name), removed
  `TimeValue`, `render_nodes_to_string`, `server_config_from_env`,
  `request_policy_from_env`, `compression_config_from_env`, and
  `json_tracer_from_env` (use `ServerConfig.from_env()`,
  `RequestPolicy.from_env()`, `CompressionConfig.from_env()`, and
  `JsonTracer.from_env()`), moved Datastar Pro-only helpers into
  `stario.datastar.pro`, trimmed internal helpers (`AppRun`, `run_app`,
  `default_not_found`, `method_not_allowed_handler`, `normalized_location`,
  `ParsedCookies`) from `stario.http.__all__` (still available in their
  submodules), removed `_env` from `stario`'s root lazy surface, and prefixed
  internal `Relay` / `RelaySubscription` attributes and methods with `_` with
  `__all__ = ["Relay", "RelaySubscription"]`.

### Security

- **Datastar attribute & modifier validation**: `signal_attr_key()` now runs
  `validate_attribute_key()` and rejects `"__"`; Datastar modifier helpers
  reject `"__"` in modifier values.
- **Native buffer overflow & parser hardening**: added `PY_SSIZE_T_MAX`
  overflow guards in `Headers._add_ba`, `markup.Buf._grow`,
  `RequestExchange._buf_add`, `_reserve_request_arena`,
  `_reserve_request_headers`, `_ba_append_raw`, and `EventReader._keep`;
  guarded `stario_brotli_decoder_push_bounded` and
  `stario_zstd_decoder_push_bounded` against zero-progress stalls; skipped
  copying HTTP/1.1 trailer bytes in `client.pyx`; fixed H2 send-stall detection
  to require meaningful forward byte progress (`_h2_sent_total`, closing 1-byte
  `WINDOW_UPDATE` trickles and `<= 64 KiB` Slowloris stalls); aborted rejected TLS connections at `max_connections`; guarded
  `stario_cython.codecs` entry points with `not None` checks and made `xxh64`
  thread-safe; hardened HTTP/2 send-stall, GOAWAY, and recursion handling;
  cleared response headers in `invoke.py` before error-recovery fallback
  responses.
- **Origin, cookie, config, and shutdown hardening**: `same_origin()` rejects
  `Origin` values containing `/`, `@`, `?`, `#`, or whitespace and matches
  default ports against the scheme of `Origin`; `Accept-Encoding` rejects
  `q=nan`/`q=inf` as `0.0`; `styles()` rejects empty CSS property names;
  `@baked` preserves dynamic leading newlines inside `<textarea>`, `<pre>`,
  and `<listing>`; `JsonTracer` rejects non-finite `flush_interval`, handles
  lone surrogates per-line without dropping the batch, and falls back cleanly
  on ASCII/encoding errors; UUIDv7 generation remains monotonic under
  wall-clock regression; `ServerConfig` / `RequestPolicy` / `Client` /
  `Transport` / `TestClient` / `check_pages` reject `bool`, non-finite, and
  out-of-range timeouts and limits; TLS listeners set `ssl_shutdown_timeout`;
  `cancel_pending()` bounds shutdown wait; `_serve_reuseport` drains the leader
  listener on startup errors and shares one monotonic join deadline across
  worker threads; `filesystem._stream` checks `writer.disconnected` and aborts
  if a file shrinks mid-stream; `Relay.receive()` re-queues messages on
  cancel/deliver races and `invalidate_inbox()` clears buffered items
  thread-safely; `LoopState._open()` aborts connections opened concurrently
  with `close()` and `LoopState.acquire()` fixes waiter and `kinds` leaks;
  `Client` stops calling `freeze_owned` on user middleware closures at runtime,
  preserves multi-value headers across `_merge_headers` / `derive()` /
  `build_request()` and RFC 6265 §5.4 cookie order across paths in `_hop()`,
  preserves client default `Cookie` headers on same-origin redirects, checks
  already-expired deadlines before acquiring pooled connections, allows early
  `SETTINGS` frames on cleartext HTTP/2 (`cleartext_http2=True`), normalizes
  URL scheme case for HTTP/2 and HTTP proxies, skips decoding multi-line
  `Content-Encoding` headers, rejects explicit proxy port `:0`, holds
  `Response._reading` across `sleep(0)` during decompression, and formats
  exchange `TimeoutError` messages inside `Client.stream()`; `AppTransport` /
  `AppBody` tracks `body.task` after deferred streamed uploads and syncs queued
  handler done-callbacks before returning; `TestClient` uses a bounded
  post-cancel cleanup grace on `shutdown_timeout=0`, fixes `__aenter__` /
  `__aexit__` leak and cancel safety, handles `Max-Age <= 0` / past `Expires`
  cookie deletion and 307/308 streamed-body redirects; `check_pages()` inspects
  5xx spans after exiting `client.stream()`; `TestTracer.find_span(...,
  root_id=...)` matches finished child spans while their root span is still
  open; `Attrs` enforces immutability via `__cinit__` and free-threaded safe
  `_bind()`/`_styles_checked()` flags.

### Performance & footprint

- **Per-extension native linking & single codec compilation**: `exchange.so`
  and `markup.so` link zero external native libraries; `protocol.so` and
  `client.so` link only `libnghttp2`; `codecs.so` owns `compression_buf.c` and
  exposes a C API capsule (`_C_API`).
- **Thread-exit cleanup for TLS pools**: native codec TLS pools and scratch
  buffers (`StarioCodecTLS`) and per-thread `RequestExchange` pools now release
  memory on thread exit; decoder scratch buffers trim after oversized spikes.
- **Faster, leaner imports**: `import stario` drops from +0.75 MB RSS /
  +0.47 MB traced (5.0 ms) to +0.03 MB RSS / +0.01 MB traced (1.2 ms); server
  startup drops from +3.13 MB to +2.68 MB traced; `Client` no longer loads
  `stario_cython.protocol`.
- **Hot-path speedups**: SSE `patch_elements`/`patch_signals` 15–34% faster
  (with `is_sse` fast path and single-allocation joins); traced JSON 32%
  faster; HTML page responses 15–23% faster (SWAR-looped `_write_escaped`,
  `noexcept` markup helpers, unchecked `Attrs` construction); HTTP/2 server
  responses 9–20% faster (`nghttp2_session_get_stream_user_data`, pure-C hex
  chunk framing, bound `transport.write`); HTTP/1.1 & HTTP/2 client exchanges
  14–31% faster (TLS `ZSTD_DCtx` reuse, direct `_next_piece()` reads, lazy
  `_is_ip()`, `memoryview` multipart slicing); `same_origin` skips `c.req`
  materialization on safe methods; Datastar fragment caches still hit existing
  entries when full; `Headers.copy()`/`merge()` in C; lock-free
  `Relay.publish()` bucket snapshots and direct waiter handoff; `_Pipe`/`_End`
  break protocol cycles on close; `@baked` recursion depth guard; no `exec()`
  in `Route.href()`.

## 5.11.3 - 2026-12-19

A pass over the security advisories of 2026 in the libraries Stario bundles
and in other HTTP servers.

### Security

- **HTTP/2: the request headers of one connection's open streams share a
  budget** ("HTTP/2 Bomb", Apache httpd CVE-2026-49975). One HPACK byte can
  name a 4 KiB table entry, so a client put 256 streams at the 64 KiB
  header limit on the wire in ~18 KiB, and with a zero window the server
  held them until `write_timeout`. `benchmarks/server/h2_header_bomb.py`
  (20 connections of 256 such streams to a path the app does not have)
  measured 17 MiB of server RSS per connection in 5.11.2 and 0.41 MiB now.
  Past 2 MiB (or twice `max_header_bytes`, if more) of decoded headers on
  open streams, a new stream gets `REFUSED_STREAM`, which a client may
  retry, and it draws from the reset budget. 256 open streams with 7 KiB of
  headers each still fit. No measurable cost per request
  (`benchmarks/server/inproc.py h2_`).
- **Wheels bundle zstd 1.6.0** (CVE-2026-124851: streaming decompression of
  malformed data could expose uninitialized memory). Stario's HTTP client
  decodes zstd responses with that API; the server does not decode request
  bodies. 1.6.0 also fixes out-of-bounds reads and writes that have no CVE.
- **Windows wheels bundle zlib 1.4** (CVE-2026-85091 in `gzwrite()`, which
  Stario does not call, and other overruns fixed in 1.4).
- **Upload filenames cannot name a folder or a drive.** `UploadFile.filename`
  already dropped the path; it now also drops a Windows drive prefix
  (`C:photo.jpg` is relative to drive C, so `folder / filename` left
  `folder`), NUL bytes, and a name of `.` or `..` (python-multipart
  GHSA-v2qr-c7qm-5hwr). A file part with such a name and bytes is a file
  with an empty filename. The filename is still the client's: do not use it
  as a path.

### Changed

- **llhttp 9.4.3 → 9.5.0** (vendored, unmodified; the optional SSE 4.2
  second parser of 9.5.0 is not built). It accepts tabs around
  `Transfer-Encoding` values, keeps a `close` after whitespace in
  `Connection`, and needs CR before LF on an HTTP/0.9 request line.
- **Linux and macOS wheels bundle nghttp2 1.71.0**, as Windows wheels did.
- **Release builds use cibuildwheel 4.4.0** (CPython 3.14.11 and refreshed
  manylinux images; 4.3.2 to 4.3.4 distrust the compromised eMudhra
  intermediates).

## 5.11.2 - 2026-12-15

### Fixed

- **`AppTransport(app, http2=True)` (and `TestClient(http2=True)`) no longer
  hangs on a request body past 2 MiB.** The in-memory pair answers inside a
  write: the WINDOW_UPDATE that `c.req.body()` sends brought the next MiB of
  DATA before the read started to wait, and nothing woke the read. The call
  then hung until the client's deadline (600 s by default). `c.req.stream()`
  hung the same way when the handler awaited something before it read. Both
  reads now take what arrived during the unpause instead of waiting. Real
  sockets never deliver data inside a write, so `serve()` was not affected;
  a benchmark of large uploads (`benchmarks/server/large_upload.py`) shows
  no change on sockets.
- **A `write(); await w.drain()` loop no longer holds the event loop after
  a client resets a TLS connection on uvloop.** uvloop's TLS transport drops
  the writes and keeps `is_closing()` False until its `connection_lost` runs
  on the loop, so `drain()` had nothing to wait for and never yielded: an
  endless stream (SSE in `c.alive()`) spun at 100% CPU and the server
  stopped answering. `drain()` now yields at least once per 256 calls that
  had nothing to wait for. Found by `benchmarks/server/body_stress.py`, a
  stress run of large bodies and streams against `serve()`; the asyncio
  loop was not affected.

## 5.11.1 - 2026-12-10

### Fixed

- **A lazy name no longer fails with `KeyError` when two threads load its
  package at once** (Python 3.14 and older). CPython takes a module out of
  `sys.modules` for a moment when its load ends, and a thread that imports
  a submodule in that moment gets `KeyError` for the parent package.
  Stario's lazy names now wait for that package and import again. A plain
  `import` statement in your own code still meets the race, as it does for
  every package; Python 3.15 fixed it.
- **`VirtualTimeLoop` starts its clock at the same value in every loop**
  (`stario.testing.vtime.START`, 2**20 s), not at `time.monotonic()`. Whole
  and half seconds now add exactly, so a deadline on a tick boundary fires
  on that tick on every run, not one tick late on some hosts. `loop.time()`
  of a new loop is no longer near `time.monotonic()`.
- **A lazy name no longer fails with "cannot import name ... from partially
  initialized module" when threads load Stario at once** (Python 3.12 and
  newer, free-threaded builds most). CPython's import deadlock check can
  see a cycle that never existed and hand back a module another thread is
  still running. Stario's lazy names now wait for that thread and import
  again. A real circular import still fails as before.

## 5.11.0 - 2026-12-10

Signals can be read typed. A 5.10 app upgrades with no edit.

### Added

- **Typed signals:** `read_signals(req, Schema)` takes a `TypedDict` class
  and returns that type, so the type checker knows each key. Stario checks
  the top level: a missing required key, or a `str`, `int`, `float` or
  `bool` key (or its union with `None`) with another JSON type, raises
  `RequestBodyError` (400). An `int` passes for `float`. Lists, nested
  objects and unnamed keys pass through unchecked. `read_signals(req)`
  without a schema is unchanged.

## 5.10.0 - 2026-12-10

Stario is now an HTTP client too. `stario.Client` calls outside APIs over
HTTP/1.1 and HTTP/2 with no new dependency, and `TestClient` runs on it.
`import stario` is lighter: every name loads on first use.

A 5.9 app and its tests upgrade with no edit. A write never raises: no
5.9 app sees a new exception from writing. Where `TestClient` will
behave differently in 6.0, 5.10 keeps the 5.9 behaviour and warns at your
line with the 6.0 spelling (see Deprecated). The design is in
`docs/client-design.md`.

Documentation:

- Recipes: https://stario.dev/docs/how-tos/outside-apis
- Reference and full rules: https://stario.dev/docs/reference/client

### Added

- **`stario.Client` and `stario.Transport`**, in the root import. They load
  on first use, so a server that never calls out does not import them.
  `Client` is policy. `Transport` is connections.
- **Requests:** `get`, `post`, `put`, `patch`, `delete`, `head`, `options`,
  `query` and `request`. The names are httpx's, plus `query` (httpx has none).
  The shortcuts' keywords are typed (`**kwargs: Unpack[...]`), so a type
  checker refuses a wrong one.
- **Responses and streams:** `client.stream(...)` returns at the headers.
  `body()`, `iter_bytes()`, `iter_lines()` and `iter_events()` read the
  rest. `iter_events()` reads server-sent events by the WHATWG rules.
  `iter_lines()` holds a line of at most `max_line_length` characters
  (1 MiB) and `iter_events()` an event of at most `max_event_bytes`
  (1 MiB); past either the response ends with `ProtocolError`.
- **The `stario.http.client` names:**
  - `Request`, `Response`, `CookieJar`
  - `ClientMiddleware`, `Send`
  - `ClientError`, `ConnectError`, `ProtocolError`, `ResponseTooLarge`,
    `StatusError` (five, besides the builtin `TimeoutError`)
  - `tls_context`

  Reading a response on another event loop raises a private `ClientError`
  subclass: it signals a programming bug, so it is not a public name.
- **`bearer(token)`:** the middleware for a bearer token. `token` is a
  string or a function. It adds nothing on a hop that left the origin.
- **`AppTransport(app)`:** a Stario app as the other end of the client, in
  memory. It replaces `httpx.MockTransport` in app tests. `http2=True` runs
  the HTTP/2 path.
- **`TestClient(http2=True)`:** runs the server's HTTP/2 path in memory.
- **`stario.datastar` exports `string_literal` and `SignalValue`.** The
  `stario.datastar.format` paths keep working.
- **Defaults:** `timeout` 30 s, `connect_timeout` 10 s,
  `max_response_bytes` 10 MiB. An unused connection closes after 90 s. No
  cookies, no redirects. `None` turns a limit off, and it has to be written.
- **Deadlines fire on time.** `timeout`, `connect_timeout` and
  `stall_timeout` sit on the loop's 1 s tick; one that falls before the
  next tick gets a `loop.call_at` timer of its own, so `timeout=0.2` ends
  the call at 0.2 s. A call that ends before the last second of its
  deadline arms no timer.
- **Uploads:** a large body goes out in 64 KiB pieces, each written once
  the socket took the one before (HTTP/1.1: a bytes body over 256 KiB and
  any large streamed piece; HTTP/2: at most 64 KiB of frames per write).
  So `stall_timeout` sees a slow, steady upload move. A streamed upload
  stops when the response ends or a final head of 300 or more arrives (Go's
  rule; a 1xx or 2xx head lets the upload go on), and the response is
  returned: a server that answers 413 and stops reading no longer makes the
  call time out. The client looks for that answer between pieces and while
  it waits for the socket or the window, not while the body's own iterator
  waits for data (Go reads the response at the same time). The HTTP/1.1
  connection then closes after the response; the HTTP/2 stream ends with
  `RST_STREAM` `NO_ERROR` (RFC 9113 8.1).
- **Transport:** one retry, only where nothing can happen twice, never on a
  status code. HTTP/2 pings (15 s), bounds its receive window and refuses
  server push. HTTP/1.1 has no pipelining. Addresses are tried as RFC 8305
  says. Proxies come from `HTTPS_PROXY`, `HTTP_PROXY` and `NO_PROXY`; no
  SOCKS.
- **Tracing:** `span=c.span` records a `client.request` step, without the
  query and the headers.
- **Free threading:** one client is safe to share between worker loops. How
  the work scales with the loops is not measured yet.
- **`w.disconnected`:** True once the request's client left (an HTTP/1.1
  disconnect, an HTTP/2 stream reset or a lost connection), the same
  signal as `c.disconnected`. A broadcaster that holds only `w` drops a
  gone subscriber with `if w.disconnected: subs.remove(w)`. `w.closing`
  is True in more cases: also while the connection closes or the app
  drains. A connection the server closed reads True too, once it has
  closed (a later turn of the event loop, not yet when the body read
  raises); `w.server_closed` is True at once and tells the two apart.

Benchmark (`benchmarks/client/README.md`, Apple M1, TLS): 100 small JSON
requests at a time run at 31,970 requests/s with Stario, against 521 with
httpx and 21,588 with aiohttp. An open HTTP/1.1 stream over TLS costs
319 KB, against 58 KB for httpx: asyncio's TLS layer keeps a 256 KiB read
buffer.

### Security

- **The server bounds chunk extensions** (CVE-2024-22019 class). The
  extensions of one chunk-size line may take 16 KiB; past that, the
  request ends with 400 and the connection closes. 5.9 read them without a
  limit: one line of `1;` and 1 GiB of extension bytes was parsed in full
  for a 1-byte body, outside `max_body_bytes` and the body timeout.
- **The server refuses chunked bodies that are mostly framing**, with Go's
  rule for CVE-2023-39326: each chunk may carry 16 bytes of framing (size
  line, leading zeros, extensions, CRLFs) plus twice its data, and the
  excess may not pass 16 KiB. Past it: 400 and close, or only the close
  once the response has started. The rule holds while a handler reads and
  while the server drains. Real uploads (1-byte chunks, 8 KiB chunks)
  pass.
- **The server counts header whitespace against `max_header_bytes`.** The
  whitespace before a field value was outside the count: 1000 fields of
  `a:`, 15 KB of spaces and `x` (15 MB) passed the 64 KiB default, in the
  head and in chunked trailers. The head is now also measured on the wire,
  from the request target on, and trailers are counted in wire bytes. A
  head over `max_header_bytes` on the wire gets the 431 of an over-long
  head. One more than 16 KiB over it ends with 431 and a close at once, and
  the rest is not read; 5.9 read an over-long head to its end, however
  long, to answer a keep-alive 431. Ordinary heads are smaller on the wire
  than in the count (each field is charged 32 bytes), so they are not
  affected.

The client's rules hold whatever a redirect function says. Each rule has a
test. The full rules are at https://stario.dev/docs/reference/client.

- Decompression is bounded: `max_response_bytes` counts decoded bytes, and
  a bomb raises `ResponseTooLarge`. A zstd response may use a window of at
  most 8 MiB (RFC 9659); a frame that asks for more fails with
  `ProtocolError` at its header, before the window is allocated (libzstd
  allows 128 MiB, which a 5 KB frame could make one stream hold).
- A `base_url` keeps every request on its origin: a scheme, `//`, a
  backslash, or `.` and `..` segments raise `ValueError`.
- A redirect to another origin drops the default headers, the params, and
  `Authorization`, `Cookie` and `Proxy-Authorization`.
- A redirect from `https` to `http` is not followed.
- TLS is verified by default, and no flag turns it off. A context that
  does not check certificates or host names is used as given, with a
  warning; `tls_context(cafile=...)` is the way for a private CA.
- The response parser refuses the request-smuggling shapes, among them
  any second `Content-Length` field (even an equal one) and a list value.
- The client refuses a URL with a user name, a CR or LF in a header, an
  odd host name, and a `Host`, `Content-Length` or `Transfer-Encoding`
  header from the caller: the client writes those three itself (only a
  streamed body may declare its own `Content-Length`).
- Cookies follow RFC 6265, and the jar has size limits.
- Bytes nobody asked for close the connection.
- Error messages, and the `repr` of a `Request` or `Response`, show a URL
  without its query string, fragment and credentials.
- A proxy URL with a path, a query or an `@` after the host is refused. The
  absolute-form target sent to an HTTP proxy has no fragment.
- A body is never cut short: a close without `close_notify` fails it.

A client middleware runs on every hop of a redirect chain. A middleware
that adds a credential must check `request.left_origin`. `bearer` does.

What the client does not do, so an app has to:

- **No guard against private addresses.** An app that fetches URLs that its
  users give must check the host itself. The client connects to
  `127.0.0.1`, `10.0.0.0/8` and `169.254.169.254` like any address. A check
  of the URL text is not enough: the resolver reads `http://127.1/` as
  `127.0.0.1`, and a name can resolve to a private address.
- **No public-suffix list by default.** The jar cannot know that `co.uk` is a
  public suffix unless the app passes `CookieJar(public_suffix=...)`. A client
  with `cookies=True` should talk to sites the app trusts.
- **Only three headers are dropped on a redirect to another origin.**
  `authorization`, `cookie` and `proxy-authorization` do not follow. Any
  other header of the call, such as `x-api-key`, does. Put a key in the
  default `headers` of the client, or use `bearer`.
- **A redirect back to the first origin** gets the default headers and the
  call's headers again.
- **A DNS lookup cannot be cancelled.** `connect_timeout` ends the wait,
  but the lookup thread runs on. Many requests to a name that does not
  answer can fill the default executor of asyncio.
- **A body that ends where the connection ends** fails with `ProtocolError`
  after a reset, or a TLS close without `close_notify`. Through
  `client.stream()`, the bytes read before the error stay with the caller.
- **A path under `base_url` is checked as text.** An encoded slash alone
  (`group%2Fproject`) passes.

### Changed

- **`TestClient` runs on the client.** It is a `Client` whose transport is
  the app. What a 5.9 test observes stays, each checked against 5.9.0:
  - `client.cookies` is a plain dict that is read on every request;
  - 301, 302 and 303 turn any method but HEAD into a GET;
  - the query is written again as 5.9 wrote it (`?q=a b&flag` goes as
    `q=a+b&flag=`);
  - a `host` header is sent as given;
  - a test's own `content-length` is replaced by the body's length, and its
    `transfer-encoding` is sent next to it, so the app answers 400 (both
    warn: see Deprecated);
  - leaving a `stream()` block waits for the handler until the request's
    deadline (`request_timeout`, 30 s), then cancels it;
  - a redirect chain that fails (too many redirects, a timeout) records
    each hop it read in `client.exchanges`;
  - `raise_for_status()` says `"404 Not Found: <the whole body>"` (the
    client's own says only `"404 Not Found"`, the body stays on
    `exc.response`), and too many redirects says `"Too many redirects. Exceeded configured limit of
    20."`, as `RuntimeError` subclasses (`StatusError`, `ClientError`);
  - every 5.9 module path under `stario.testing` imports.

  `TestResponse` is still the 5.9 dataclass. `TestResponse` and
  `TestStreamResponse` are also the client's `Response` plus `span_id`, so
  they gain `http_version`, `elapsed` and `iter_lines()`.
- **Three 5.9 errors in `TestClient` are fixed:**
  - a stream with `Content-Encoding` is decoded as it arrives (5.9 raised
    `RuntimeError`);
  - a charset that Python cannot use reads as UTF-8 (5.9 raised
    `LookupError`);
  - a 3xx with an empty `Location` is returned, not followed (5.9 followed
    it to the same URL until the redirect limit).
- **`xxh64` is part of `stario_cython.codecs`.** Fingerprints are
  byte-identical to 5.9.0, so no asset URL changes. The separate extension
  is gone: about 100 KB of RSS less.
- **One cookie wire format for the server and the client.** `Set-Cookie`
  lines are byte-identical to 5.9.0.
- **The free-threading helpers are in `stario_cython.exchange`:** `freeze`,
  `freeze_owned`, `freeze_code`, `new_shared`, `Shared` and
  `FREE_THREADED`. Server code can use them without loading the client.
- **`import stario` is lighter.** It no longer imports `asyncio`, and the
  server does not load the client. Resident memory of a fresh process
  (CPython 3.14, Apple M1; `tests/test_import_memory.py` guards it):

  | | 5.9 | Now |
  |---|---|---|
  | `import stario` | 34.3 MB, 271 modules | 22.1 MB, 89 modules |
  | An app with a running server | 34.9 MB | 31.6 MB |
  | `from stario import Client` | 36.8 MB | 31.1 MB |
  | `from stario.testing import TestClient` | 39.4 MB | 32.6 MB |

  On 3.14t: `import stario` 40.2 to 24.9 MB, a running app 40.6 to 36.5 MB.
- **An HTTP/2 reset no longer cancels the handler; it marks the client
  gone, as on HTTP/1.1.** 5.9 cancelled the handler of a reset stream. Now
  a client that leaves is a signal on both protocols, as in Go's net/http:
  - `c.disconnected` turns True, and `c.alive()` ends its block (its
    `async with` and `async for` forms work as before);
  - the handler runs to its end: a form POST is not cut off between two
    steps, and the code after a `while not c.disconnected:` loop runs;
  - its writes go nowhere and never raise, and a body read raises
    `ClientDisconnected`, as on an HTTP/1.1 disconnect.

  One rule for writes, as in Go's net/http (where `Write` returns an error
  most code ignores and `r.Context()` is the signal): `write()`, `drain()`,
  `respond()`, `end()` and `write_headers()` to a client that left do
  nothing and never raise, on HTTP/1.1 and HTTP/2, in any task, until the
  request finishes. HTTP/1.1 in 5.9 already worked so. A request finishes
  when its handler returned and its response is complete; as in 5.9, a
  `write()`, `respond()` or `write_headers()` to it then raises
  `StarioRuntime`. `await w.drain()` to a client
  that left yields to the event loop once, so a
  `while True: w.write(...); await w.drain()` loop can no longer hold the
  event loop. Check `c.disconnected` (or `w.disconnected`) or use
  `c.alive()` to stop. A handler that ends with `ClientDisconnected` (from
  a body read) while its client is gone is a quiet end: no error is
  logged.

  One connection holds at most 64 handlers of reset streams that still run.
  A reset past that cancels the oldest of them, as 5.9 did to every one. New
  streams are never refused for them, so a client that stays inside the 256
  stream limit is never refused. The rapid-reset budget (CVE-2023-44487,
  CVE-2025-8671) and its GOAWAY stay. When the connection closes, its reset
  handlers still running are cancelled 5 s later.
- **At an HTTP/2 reset, `except asyncio.CancelledError` in a handler no
  longer runs,** because nothing cancels it (unless it waits in
  `c.alive()`). Its `finally` runs when the handler ends.
- **The span of a reset request gets `request.client_left` only when the
  handler did not answer** (or ended with `ClientDisconnected`). A handler
  that answers after the reset leaves a span without that attribute and
  without a status code: its response went nowhere. 5.9 cancelled such a
  handler and always set the attribute.
- **Free-threading fixes.** The llhttp settings are built once, at import,
  and the shutdown flag is atomic. The import graph has no cycle, so a
  first use from two threads cannot deadlock. Outgoing connections of a
  worker loop close when that worker drains.
- **HTTP/1 keep-alive follows Go's net/http and RFC 9112:**
  - A response head says `Connection: close` when more than 256 KiB of the
    request body is still unsent, or a chunked body is unfinished and
    unread, or a read of it failed (RFC 9112 9.6). As in Go, the handler
    can still read the body after that response: the connection closes
    (a lingering close) when the handler returns. After the handler
    returns, the server drains at most 256 KiB of an unread body on a
    kept connection (5.9 drained up to `max_body_bytes`), counted in wire
    bytes, chunk framing included. The drain has one deadline,
    `keep_alive_timeout` (`body_timeout` when that is off), which drained
    bytes do not move. It starts when the handler returns, so a client that
    sends nothing more after that is closed at it too (5.9 could leave such
    a connection with no deadline at all).
  - `w.server_closed` is True when the server, not the client, ended the
    connection (a malformed body, trailers past the limit). A handler that
    then ends with `ClientDisconnected` is not marked
    `request.client_left`. A handler that then returns without a response
    is not logged as an error: the server's 400 or 431 was the answer, and
    the span gets `request.server_closed`. A protocol error behind
    pipelined requests marks only the failing request; the requests before
    it are answered normally and their `w.server_closed` stays False.
  - While the app shuts down, every HTTP/1 response head says
    `Connection: close` (5.9 closed without saying so).
  - Chunked trailers count against `max_header_bytes` together with the
    head, in wire bytes. Past it the request ends with 431 and a close, or
    only a close if the response has started (5.9 read trailers without a
    limit).
  - An HTTP/1.0 request with `Connection: keep-alive` gets
    `Connection: keep-alive` on a response of known length (RFC 9112
    C.2.2), so the client reuses the connection. A streamed HTTP/1.0
    response still closes.

### Deprecated

Each name keeps its 5.9 behaviour, warns with the replacement at your line,
and is removed in 6.0. `TestClient` used the normal way does not warn.

`stario_cython`:

- **`stario_cython.xxh64`:** import `xxh64` from `stario_cython.codecs`.
  Removed in 6.0.

`stario.datastar`:

- **The 5.8 `debounce=` and `throttle=` tuple warnings** now point at your
  line, so the default warning filters show them. A filter keyed to
  `stario.datastar.attributes` no longer matches.
- **`stario.datastar.format.legacy_duration`, `legacy_duration_ms` and
  `warn_deprecated`:** internal helpers, now warning. Removed in 6.0.

`stario.testing`:

- **`TestStreamResponse.iter_events()` without `rules=`** reads by the 5.9
  rules and warns once when 6.0 would give another result. In 6.0 it
  follows WHATWG, as `Response.iter_events()` does now:
  - a heartbeat or an event with no data is not yielded;
  - the `id` carries over to later events;
  - exactly one space is stripped after the colon;
  - a line that starts with a space is not a continuation, and a CR alone
    ends a line;
  - key order is `event`, `data`, `id`.

  Write `iter_events(rules="whatwg")` to read by the 6.0 rules now, with no
  warning.
- **An event over `max_event_bytes` under the 5.9 rules** (1 MiB, 65 bytes
  per data line counted on top) is yielded and warns. In 6.0 it raises
  `ProtocolError`, as `rules="whatwg"` does now. A new bound: an unfinished
  event over 64 MiB ends the stream with `ProtocolError`.
- **A `content-length` or `transfer-encoding` header on a `TestClient`
  request** warns at your line. 5.10 keeps 5.9's outcome: the client writes
  the length from the body, and a test's `transfer-encoding` goes on the
  wire next to it (the app answers 400). In 6.0 both raise `ValueError`, as
  on `stario.Client`. Leave them out. A streamed body (`content=` an async
  iterable) may still declare its `content-length`. Over HTTP/2
  (`http2=True`, which 5.9 did not have) `transfer-encoding` raises now.
- **`stario.testing.wire` and `stario.testing.request`:** use `TestClient`,
  or `Client(transport=AppTransport(app))`. `Client.build_request(...)`
  builds the request of a call; set each field with
  `request.headers.set(name, value)` to merge headers. Removed in 6.0.
- **`stario.testing.cookies`, `encode` and `types`:** the import raises
  `ModuleNotFoundError` in 6.0. The warning of a name says what to write.
  - `cookies.parse_set_cookie_headers`, `encode.parse_response_cookies`:
    read `response.cookies`;
  - `cookies.merge_cookie_jar`: `TestClient` updates `client.cookies`;
    `Client(cookies=True)` keeps a `CookieJar`;
  - `cookies.serialize_cookie_header`: no replacement;
  - `cookies.morsels_from_lines`: `stario.cookies.morsels_from_lines`;
  - `encode.encode_request_body`, `encode.expand_pairs`:
    `Client.build_request(method, url, json=..., data=..., files=...)`;
  - `encode.decode_content_encoding`: no replacement;
  - `encode.parse_set_cookie_headers`: read `response.cookies`, or with no
    response, `{name: m.value for name, m in
    stario.cookies.morsels_from_lines(lines) if m.value}`;
  - `encode.FileData`, `FormData`, `QueryParamInput`: no replacement;
  - `encode._encode_multipart`, `encode._quote_disposition`: private, no
    replacement;
  - `types.CookieMap`, `FileData`, `FileValue`, `FormData`, `FormValue`,
    `HeaderMap`, `QueryParamInput`, `QueryScalar`, `QueryValue`: annotate
    with `Mapping[str, str]` and the like;
  - `types.Headers`: import it from `stario.http.headers`.

### Client, aligned with Go's net/http

Nine changes to the client before 5.10 is tagged. Each has a test in
`tests/client/test_go_alignment.py`. `TestClient` keeps its 5.9 behaviour
for the redirect hop body, the redirect methods and the decoded headers.

Added:

- **`Transport(max_idle_connections_per_host=100)`.** A finished HTTP/1.1
  connection released over the cap is closed, so a burst of N parallel calls
  no longer leaves N connections open for 90 s. The cap is 100 per origin
  per event loop. Go differs: its `MaxIdleConnsPerHost` defaults to 2 per
  host, and its 100 is `MaxIdleConns`, one total across all hosts. `None`
  keeps all, `0` keeps none. HTTP/2 is one connection per origin and is not
  affected.
- **A streamed upload with a known length.** With `content=` an async
  iterable and a `content-length` header (one value, plain digits), the
  body goes out with that length and no chunked framing, on HTTP/1.1 and
  HTTP/2. A stream that yields fewer or more bytes raises `ProtocolError`
  and closes the connection or resets the stream; no byte past the declared
  length is sent. `content-length` stays refused with a bytes body and with
  no body; `transfer-encoding` and `host` stay refused. (`TestClient` keeps
  5.9's handling of the first two, with a warning: see Deprecated.)
- **`CookieJar(public_suffix=...)`** (keyword-only): a function `(domain) -> bool`. A
  `Set-Cookie` whose `Domain` is a public suffix is ignored, or host-only
  when it is the request host (RFC 6265 section 5.3, step 5). Stario ships no
  list: build the function from the `publicsuffixlist` package (see the
  class docstring). With no function, nothing changes.
- **`Response.decoded_from`:** the encoding the client decoded the body from
  (`"gzip"`, `"br"`, `"zstd"`, `"deflate"`), else `None`.

Changed:

- **A redirect hop's body is read up to 2 KiB** (Go's maxBodySlurpSize). A
  body that ends within it is kept as the hop's `content` in `history`. A
  longer one closes the HTTP/1.1 connection or resets the HTTP/2 stream, and
  the hop's `content` is empty. Before, a hop was read whole, up to
  `max_response_bytes`, and a large one raised `ResponseTooLarge`. As in
  Go, an error in that read (a corrupt encoding, a body cut short, a TLS
  close without `close_notify`) is ignored: the hop's `content` is empty,
  its connection is not used again, and the redirect is followed. The hop
  is read before `max_redirects` is checked, as Go does.
- **A decoded response has no `Content-Encoding` and no `Content-Length`**
  in `response.headers` (Go does the same), so that forwarded headers match
  the body in hand. This is decided when the headers arrive, for any
  response that can have a body (not HEAD, 204 or 304), even an empty one;
  the decoder itself is built at the first body byte. An app that reads
  these headers after a call reads `response.decoded_from` instead.
- **`idle_timeout` is `stall_timeout`:** `Client(stall_timeout=)`, and the
  `stall_timeout=` of `request()`, `stream()`, `build_request()` and
  `Request`. It is the longest gap between bytes. "Idle" now means an idle
  connection (`idle_connection_timeout`). `TestClient` never had the
  argument.
- **`raise_for_status()` of the client says only the status and reason.** A
  vendor's body can echo a token into logs and spans; it stays on
  `exc.response`. `TestResponse` keeps the 5.9 message with the body.
- **Retries:** `X-Idempotency-Key` counts as `Idempotency-Key`. A request
  that failed on a reused connection before any byte was written is retried
  once for any method, when its body is empty or bytes. A stream body is
  never retried. The rule for a request that was sent is unchanged.
- **TCP keepalive:** every client socket sets SO_KEEPALIVE, with probes
  after 30 s idle and every 30 s where the platform names the option
  (Go's DefaultTransport dialer).
- **A redirect drops the body on 301, 302 and 303 for every method,** as
  Go does (a GET or HEAD body included). `max_redirects` counts redirects
  followed, 10 by default (httpx's default is 20); Go stops after 10
  requests, which is 9 redirects.
- **`CookieJar` takes `public_suffix` by keyword only.** Nothing else about
  the jar changed.

Security:

- **301 and 302 turn any method but GET and HEAD into a GET with no body**
  (Go's rule in client.go; RFC 9110 15.4.2 and 15.4.3 allow it only for POST,
  so this is a stricter choice). Before, only POST did, so a `PUT` or
  `DELETE` body went along with a 302 to another origin. `QUERY` is safe and
  idempotent: on 301 and 302 it keeps its method and a bytes body, and a
  reused connection that dies is retried for it as for GET. 303
  turns any method but HEAD into a GET; 307 and 308 keep the method and
  resend only a body that can be sent again. `content-type` and
  `content-length` go with the body.
- **Never a byte past a declared stream length** (request smuggling): the
  writer stops and fails first.

## 5.9.0 - 2026-11-24

Safer escaping, Datastar helpers that say when a call cannot mean what it
looks like, and faster Datastar pages. A changed behaviour that an app
could depend on keeps its 5.8 meaning and warns with the 6.0 spelling (see
Deprecated). New errors are only for the security fixes and for `__` in a
`data.class_` / `data.attr` / `data.style` name, which Datastar already
misread. Two signal-filter fixes change what is sent without a warning:
`include=` names are exact, and `exclude=` keeps `_` signals out (see
Changed).

### Security

From an audit of every escaping rule (rendered cases, and Datastar's own
expression compiler for the Datastar ones).

- **A `SafeString` attribute value escapes `"`, `<` and `>`.** `@baked`
  returns a `SafeString`, so `h.Div({"title": tip(user_text)})` could end
  the value and add `onfocus=...`. `&` stays, so entities you wrote
  (`&nbsp;`) keep their meaning. `Attrs` stays the way to write raw
  attribute bytes.
- **A `javascript:` URL in `href`, `src`, `action`, `formaction` or
  `xlink:href` raises.** Only `javascript:` runs code as your site; other
  schemes pass (`mailto:`, `tel:`, app links, `<a download
  href="data:...">`, since browsers block `data:` pages). The check reads the
  scheme as a browser does (case, leading spaces and controls, tabs and
  newlines inside it). `SafeString("javascript:void(0)")` opts out. Cost:
  about 5 ns for a relative URL and 16 ns for an absolute one, on these
  attributes only; other keys are matched in C and pay nothing.
- **A `styles()` value cannot swallow the next declaration.** An
  unclosed quote, `(` or `[`, a line break inside a quote, and any `/*`
  now raise, as `; { } \` did:
  `styles({"background": "url(https://x/a", "display": "none"})` wrote
  `background:url(https://x/a;display:none;`, and the browser read
  `display:none` as part of the URL. Cost: about 16 ns per call.
- **`sse.execute_script(code)` raises on `</script` and `<!--`,** as
  `h.Script` does. Before, such code ended the script element and the rest
  became page markup.
- **A `@baked` raw-text slot follows a direct `h.Script(...)` call:** an
  element in the slot raises (it used to render its HTML into the script),
  and a `SafeString` goes out unchecked.

### Added

- **`from stario import HtmlElement, SafeString, baked, render`**: the
  same objects as in `stario.markup`, which still works. Datastar names stay
  in `stario.datastar`. `from stario.http import ServerConfig` works as
  well.
- **Attributes may come after children:** `h.I("🗑", {"class": "icon"},
  data.on("click", ...))` renders `<i class="icon" data-on:click=...>🗑</i>`.
  Before, it raised `StarioError` when the call ran, often inside a live
  stream where only the server log showed it. Attributes first stays the
  fast path.
- **`classes()` and `styles()` as a mapping value:** `{"id": "c", "class":
  classes("card", {"on": active})}`. An `Attrs` value must render the one
  attribute it is the value of; anything else raises with the fix.
- **`data.signals` and `SSE.patch_signals` take any Mapping or Sequence
  value.** `{"tags": tags}` with a `list[str]` variable passes the type
  checker; a tuple or a mapping object is sent as a JSON array or object.
- **`HtmlElement` includes `list[Element]` and `list[str]`**, so
  `items = [h.Li(t) for t in tags]` passes as a child and as a
  `-> HtmlElement` return without an annotation.
- **`sse.replace_url(url)`** sets the address bar without a reload or a
  history entry, escaped like `navigate`. Before, apps wrote
  `execute_script("history.replaceState(...)")` with their own escaping
  (30 of 77 agent-built apps did).
- **`data.on`, `data.init` and `data.effect` take several statements:**
  `data.on("submit", at.post(SAVE.href()), "$_edit = false", prevent=True)`
  renders `@post('/save'); $_edit = false`. Before, the statements were
  joined with an f-string or `+ "; "`. `on_interval`, `on_intersect` and
  `on_signal_patch` take several statements too.
- **`literal(value)`** writes a Python value as a JavaScript literal:
  `f"$tags = $tags.filter(t => t !== {literal(tag)})"`. Text, numbers,
  booleans, `None`, and mappings and lists of them (`StrEnum` and
  `IntEnum` members as their values). It is `string_literal` for any
  JSON-shaped value; `string_literal` stays. NUL is written as `\x00`.
  `payload=literal({"title": title})` sends data. From `stario.datastar`.
- **`at.*(payload=str)`: one JavaScript expression,**
  `payload="{id: $id, title: el.value}"`. In 5.8 a `str` failed with
  `AttributeError`.
- **`is_datastar(req)`**: true when Datastar sent the request (the
  `Datastar-Request` header). Branch on it where page loads and Datastar
  requests reach one handler. From `stario.datastar`.
- **`Debounce("300ms", leading=True)` and `Throttle("1s", trailing=True)`**
  set the edge flags with booleans. The defaults are Datastar's own
  (debounce: trailing edge only; throttle: leading edge only), and both
  edges off raises. They replace the `("300ms", "leading")` tuples.
- **`data.on(..., window=True | document=True | outside=True)`**, Datastar's
  own modifier names. One at most; two raise.
- **`at.get(..., retry_interval="2s", retry_max_wait="30s")`**: durations,
  sent to Datastar in milliseconds. A number raises here: these are new.
- **`stario.json.dumps_script(value)`**: JSON that is safe inside a
  `<script>`, with `<`, `>`, `&`, U+2028 and U+2029 escaped. Still valid
  JSON and JavaScript. `h.Script(dumps(data))` raises when the data holds
  `</script`; its error now names `dumps_script`.
- **`stario.testing.check_pages(client)` and `check_page(client, url)`**:
  `assert not await check_pages(client)` starts at `/` and at each GET route
  without a path parameter, follows app links and redirects, and fails with
  one line per problem: a 5xx (with the exception), a 4xx of a start page
  or a link, two elements with one `id`, or more URLs than `limit=` (500).
  A 4xx of a route that no page links to is no problem (a sign-in page).
  `skip_errors=(httpx.ConnectError,)` skips pages that need a service the
  test does not run; nothing is skipped by default. A URL that sends
  nothing in `timeout=` (2 s) is a stream and is listed in `.skipped`.
  `checks=` adds your own checks. No Datastar checks.
- **A `PORT` warning at startup:** Stario still reads only `STARIO_PORT`.
  When `PORT` is set to another port and `STARIO_PORT` is not, a
  `RuntimeWarning` says that Stario listens on 8000 and names
  `STARIO_PORT=$PORT`. `PORT=8000` does not warn.

### Changed

- **The same Datastar helper call returns the same fragment.** `data.on`
  with modifiers, `data.bind`, `data.attr` and the `at.*` fetch actions
  keep what they built in a bounded cache (4096 entries each), like
  `classes()`; on free-threaded builds the cached fragments are immortal.
  A full cache is no longer read, so a call then costs what it costs to
  build. Calls that warn (see Deprecated) are not cached, so each one
  warns. Best of seven runs against 5.8.3:

  | | 5.8.3 | 5.9.0 |
  |---|---|---|
  | 100-row table, plain markup | 64 µs | 64 µs |
  | 100-row table, a Datastar URL per row | 215 µs | 157 µs (208 µs with full caches) |
  | 100-row table, the same attributes on each row | 183 µs | 97 µs (127 µs with full caches) |
  | `at.post("/save")` | 684 ns | 225 ns |
  | `data.on("input", ..., debounce="300ms")` | 1.0 µs | 0.35 µs |
  | `data.on("click", "$a = 1")` | 344 ns | 430 ns |
  | `data.init("$a = 1")` | 149 ns | 189 ns |

  `data.on` and `data.init` without modifiers cost 40–90 ns more: a
  function that takes `*statements` is slower to call.
- **`include=` / `exclude=` names are exact signal paths.** `["id"]`
  matches `id` and `id.x`, not `video` or `form.idx`. A `str` is still a
  regex.
- **`exclude=` on a backend action keeps local signals out.** Datastar
  applies its `(^|\.)_` default only when `exclude` is absent, so any
  `exclude=` used to send `_` signals to the server. Stario now adds the
  default to your pattern. A slash-delimited pattern (`"/^secret/"`) keeps
  working: Stario strips the slashes, as Datastar does.
- **A duration error names the fix:** `"1.5s"` (raised in 5.8 too) says
  to write `'1500ms'`, because a dot splits Datastar modifiers.
- **`data.class_`, `data.attr` and `data.style` refuse `__` in the name.**
  It starts a Datastar modifier, so the rest changed how the attribute
  worked.
- **Datastar 1.0.5:** `ModuleScript()` loads `@v1.0.5` (bug fixes: `retry:
  'never'` stops, `data-bind` on number and date inputs).
- **`debug_inspector()` lives in `stario.datastar`.** It shows Datastar
  signals, so it belongs with the other Datastar helpers. The name is the
  same; `from stario.debug import debug_inspector` still works and warns.
- **`styles()` accepts `"`, `&`, `<` and `>` in a value:**
  `styles({"font-family": '"Inter", sans-serif'})` used to raise, because
  the `;` check ran on the escaped text (`&quot;`). `; { } \` still raise.
- **A leading newline in `<textarea>`, `<pre>` and `<listing>` is kept**
  when it is in a direct `str` child. The HTML parser drops one newline
  after these start tags, so Stario writes one more.

### Deprecated

Each one keeps its 5.8 behaviour, warns with the replacement (the warning
points at your line), and goes in 6.0.

- **A number as a duration** in `delay=`, `debounce=`, `throttle=`,
  `on_interval(duration=)` and SSE `retry=`. It keeps its 5.8 meaning
  (seconds; SSE `retry=` milliseconds): `debounce=250` still waits 250
  seconds, and the warning says so. Write `"250ms"` or `"250s"`.
- **A `str` value in a `payload=` dict.** It is still a JavaScript
  expression; in 6.0 it becomes text. Write `payload=literal({"title":
  title})` for data, or one expression, `payload="{id: $id}"`. A dict
  without `str` values means the same in both and does not warn.
- **`include=` / `exclude=` together with `payload=`**: the payload
  replaces the signals, so the filter does nothing.
- **`w.html(str)` and `sse.patch_elements(str)`**: a `str` is text
  everywhere else in Stario (`h.Div(s)`). Send `h.*` markup, or wrap
  finished HTML in `SafeString`: `w.html(SafeString(template.render(...)))`.
  `bytes` go out as they are and do not warn.
- **`expression=`** on `data.on`, `data.init`, `data.effect`,
  `data.on_interval`, `data.on_intersect` and `data.on_signal_patch`: pass
  the statement as an argument.
- `at.get(url, queries)`: build the URL with `ROUTE.href(query={...})`. A
  `$signal` in `queries` was sent as the literal text.
- `retry_interval_ms=` / `retry_max_wait_ms=`: `retry_interval="1s"`.
- `data.signal(name, expression)`: its value is JavaScript, unlike
  `data.signals`, so `data.signal("name", "Bob")` read a variable `Bob`.
  Write `data.signals({...})`, or `data.computed` for an expression.
- `debounce=` / `throttle=` tuples: `Debounce(...)` / `Throttle(...)`.
- `data.on(target=...)`: `window=True`, `document=True`, `outside=True`.
- `stario.debug`: `from stario.datastar import debug_inspector`.

## 5.8.3 - 2026-11-11

A fix for multi-threaded serving on event loops other than uvloop.

### Fixed

- **`STARIO_THREADS>1` worker threads run the same loop class as the loop
  running `serve()`, whatever it is.** Before, only uvloop was mirrored: any
  other loop (loopyloop, rloop, a `uvloop.Loop` subclass) left the extra
  threads on a stdlib `SelectorEventLoop`, so one thread ran the chosen loop
  and the rest silently did not. A loop class that can't be built without
  arguments now fails startup with a `StarioError` naming it.

## 5.8.2 - 2026-11-11

A second security and performance review of the whole tree. Timings are
`benchmarks/server/inproc.py` and `inproc_paths.py` on one pinned CPU, best
of four interleaved rounds against 5.8.1 (plain builds, no profile).

### Security

- **HTTP/1: llhttp 9.2.1 → 9.4.3.** An empty `Transfer-Encoding:` was read
  as absent, so the bytes after such a request were parsed as a second
  request (request smuggling behind a front end that frames it
  differently). The vendored files are upstream's `release/v9.4.3`,
  unmodified.
- **HTTP/1: no second status after a request's own response.** A handler
  that answered a chunked upload before reading it left the connection
  open; a malformed chunk after that wrote a `400` behind the `200`, which
  a client or pooling front end reads as the answer to its next request.
  The connection now closes without writing.
- **HTTP/2: small bodies waiting for dispatch are bounded per connection.**
  Bodies up to 256 KiB are read before their handler starts, with the
  windows open: 200 stalled streams held 50 MiB on one connection, on any
  path. Past 1 MiB of such bytes a stream dispatches at its next DATA
  frame.
- **nghttp2 1.68.1 is the minimum** (CVE-2026-27135: an assertion failure
  when frames arrive after `nghttp2_session_terminate_session()`, which
  the reset budget calls). Wheels already bundle 1.70 / 1.71.
- **Response writer: a declared `Content-Length` of 16 digits or more
  overflowed a stack buffer** (a fortified build aborts the process).
- **Response writer:** a list body is counted and sent from one iteration
  (a list that changed between the two put bytes past `Content-Length` on
  the wire); an HTTP/1.0 close-delimited stream closes even if the handler
  removes `connection: close`.
- **Relay: `publish()` of a subject with thousands of dots** (a path
  parameter in `room.{id}`) cost O(length × dots) and cached the result:
  0.45 s and 400 MB for one 40 KB subject. Lookup keys now come from the
  registered `prefix.*` lengths.
- **Multipart: `filename*` is decoded as UTF-8 or Latin-1 only.** The
  client could name any Python codec: `punycode` decodes in quadratic
  time, `idna` raised past `read_form` as a 500.
- **Datastar:** `data.on(target=, case=)`, `on_intersect(threshold=)`,
  `scroll_into_view(...)` and the `DatastarAttributes` prefix are checked
  as attribute-name parts (a value from data could add an attribute);
  numeric and boolean action options must be numbers and booleans, and
  `at.intl()` quotes nested strings.
- **Markup caches** (`classes()`, attribute names) keep only short
  entries: 1024 megabyte-long class lists pinned 2 GB for good.
- **Codecs:** zstd decoding reads every concatenated frame and Brotli
  rejects bytes after the stream; stream encoders and decoders run in a
  critical section on free-threaded builds (two threads finishing one
  encoder returned it to the pool twice).
- `ParsedCookies` copies bytes-like lines to `bytes` (a `bytearray` line
  was read past its start); `RequestHeaders.__init__` run twice resets its
  hot indexes; `data_received` accepts a memoryview instead of dropping
  it; NaN timeouts are rejected; the TTY tracer escapes Unicode bidi
  controls; an idle HTTP/2 connection gives back an outbound buffer over
  64 KiB.
- **Build:** `-fvisibility=hidden`, `-fstack-clash-protection` and
  `-fcf-protection=full` where the compiler has them, `-DNDEBUG` whatever
  `CFLAGS` says; bundled native libraries are built hardened and stripped;
  CI actions are pinned to commit SHAs with a read-only token.

### Performance

| case | 5.8.1 | now | |
| --- | ---: | ---: | ---: |
| plaintext | 2.39 µs | 2.02 | -15% |
| json | 4.16 | 3.77 | -9% |
| `GET /user/{id}` | 5.04 | 4.58 | -9% |
| browser header set | 3.34 | 2.93 | -12% |
| response headers + `set_cookie` | 19.25 | 7.26 | -62% |
| multipart form | 55.85 | 31.78 | -43% |
| urlencoded form | 9.81 | 8.41 | -14% |
| in-memory asset | 11.32 | 7.98 | -29% |
| 405 / 308 | 3.64 / 2.87 | 3.16 / 2.44 | -13% / -15% |
| pipelined ×4 | 2.66 | 2.38 | -11% |
| 50-row HTML page | 43.51 | 42.81 | -2% |

HTTP/2, SSE and compressed-page cases are within ±3% (noise).

- Hidden symbol visibility: calls between the Cython modules' helpers,
  llhttp and the compression glue skip the PLT.
- `respond()` with headers set sends head and body in one write.
- `set_cookie` writes the `SimpleCookie` line without building one.
- `Assets` answers a held file with ETags and `Last-Modified` built at
  load, through the same header and body functions as every other file.
- Multipart part headers and form `Content-Type` values are memoized.
- A 405 under middleware builds its handler once per allowed-method set.
- Markup: clean text is found eight bytes at a time and copied once;
  non-ASCII text is encoded straight into the render buffer; `render()`
  of ASCII output skips the UTF-8 decode (`render` -21%, `render_bytes`
  -13% on a prebuilt page). Text where every string needs escaping
  renders 5-8% slower.

### Changed

- **x86-64 builds no longer pass `-msse4.2`** (it applied to the whole
  protocol module: SIGILL on a CPU or VM without SSE 4.2). llhttp's header
  scan loses about 45 ns on a 600-byte request, under 1% end to end.
- `filename*` with a charset other than UTF-8 or Latin-1 is read as UTF-8.
- `ParsedCookies` raises `TypeError` for a line that is not text or bytes.
- `escape.validate_attribute_key` no longer has `cache_info()`.

## 5.8.1 - 2026-11-10

Results of a security and performance review of the whole tree. Timings are
`benchmarks/server/inproc.py` on one pinned CPU, best of three interleaved
rounds against 5.8.0.

### Security

- **HTTP/2: server-side resets are rate limited (MadeYouReset,
  CVE-2025-8671).** nghttp2's reset limit counts only RST_STREAM frames the
  client sends. A DATA frame past `content-length`, or malformed trailers,
  made the server reset a stream whose handler had already started, without
  bound. Streams that close while their handler runs now draw from one
  budget (100 burst, 33/s), whoever reset them; an empty budget ends the
  connection with GOAWAY(ENHANCE_YOUR_CALM).
- **HTTP/2: an HPACK reference flood no longer stalls the loop.** One index
  byte can name a 4 KiB table entry, and nghttp2 validated every field of a
  block the server had already given up on: a 100 KB read blocked the loop
  for 289 ms. A block is now cut off (RST_STREAM) once its ignored fields
  decode to twice `max_header_bytes`, and at once when a field is rejected.
  Such blocks spend the same reset budget, so spreading the flood over
  streams ends the connection. A request just over the limit still gets
  its 431.
- **HTTP/1: a final response before `100 Continue` closes the connection.**
  A handler that answered 401/403 without reading the body left the
  connection open; a front end that then skipped the body had its next
  request read as that body (request smuggling). `Expect: 100-continue` in
  an HTTP/1.0 request is now ignored (RFC 9110 10.1.1).
- **Request body: a failed allocation fails the read.** It was reported as
  success, and body bytes were copied through a missing or short buffer
  (a crash under a memory limit, with a client-chosen `Content-Length`).
- **Cookies: a quoted value never spans `;`.** Two planted cookies
  (`a="x` ... `z=y"`) could swallow the cookies between them into one
  value an app might echo. `parse_cookie_headers` now runs the same scan
  as `c.req.cookies`.
- **`Files(untrusted=True)`** serves scripts (under every JavaScript media
  type name), stylesheets, wasm, HTML, SVG and XML as
  `application/octet-stream`. A browser ignores
  `content-disposition` and the sandbox CSP when a page loads an upload as
  a script, service worker, or stylesheet.
- **`Files`:** an 8.3-alias-shaped name (`x~1`) lists its directory only
  when it exists (a made-up one cost a `listdir` of the whole directory per
  request); files open with `O_NONBLOCK`, so a FIFO cannot hang an executor
  thread; with `follow_symlinks`, a link that resolves to a dotfile is
  hidden on every platform.
- **`read_form`** counts urlencoded pairs before decoding them. A 10 MB
  `a&a&a...` body used 570 MB and 0.7 s before its 413.
- **Datastar:** `string_literal` and `data.signals` never write an escaped
  backslash before a closing quote, which Datastar's statement splitter
  reads as an escaped quote; a value ending in `\` broke the expression.
- **Response writer:** lengths of `bytes` / `bytearray` subclasses come
  from their storage, not `__len__` / `__bytes__`; `write_headers()`
  accepts only digits in `Content-Length`, refuses conflicting values, and
  sends one canonical field;
  `proxy-connection` is dropped from HTTP/2 responses.
- `Route.href()` rejects `.` and `..` parameter values.
- Builds pass `-fstack-protector` and `-D_FORTIFY_SOURCE=2` and link with
  full RELRO and a non-executable stack on Linux, whatever the
  interpreter's own flags.

### Performance

| case | 5.8.0 | now |
| --- | ---: | ---: |
| plaintext | 2.28 µs | 2.37 |
| json | 5.52 | 4.26 |
| `GET /user/{id}` | 6.26 | 5.07 |
| JSON POST | 11.57 | 9.72 |
| 50-row HTML page | 47.31 | 44.33 |
| traced json | 16.76 | 12.76 |
| SSE `patch_signals` | 7.18 | 2.99 |
| SSE `patch_elements`, zstd | 3.10 | 2.13 |
| HTTP/2 plaintext | 5.87 | 5.31 |
| HTTP/2 json | 10.00 | 8.40 |

Plaintext is within run-to-run noise (-7% to +7% across runs).

- **JSON** encodes with one shared `json.JSONEncoder` on builds with the
  GIL. `json.dumps` with options built a new encoder on every call (which
  free-threaded builds keep doing, so threads share no encoder).
- **Tracing:** pending spans sit in a deque under one lock, and
  `JsonTracer` formats a span's fixed fields directly.
- **HTTP/2:** DATA frames up to 4 KiB are copied behind their header into
  the outbound buffer: a small response is one `write`.
- **`c.req.body()`** returns a complete body without a second coroutine.
- **Profile-guided builds.** `STARIO_PGO=1` (GCC) compiles instrumented,
  runs `scripts/pgo_train.py`, and compiles again with the profile; Linux
  wheels are built this way (`STARIO_PGO=require`: the wheel build fails
  rather than ship without a profile). On top of the table above it takes 12-16% off
  small requests in-process, 6% off the HTML page, and 13% (geometric mean)
  off the 28 cases of the new `benchmarks/server/inproc_paths.py`. A
  profile trained without those 28 cases still made them 9% faster and none
  slower. See `CYTHON.md`.
- `benchmarks/server/inproc_paths.py` measures the request paths
  `inproc.py` does not take (query, cookies, routing misses, uploads,
  forms, streamed responses, assets, HTTP/2 uploads).
- **Datastar SSE:** `patch_signals` / `patch_elements` skip per-call
  closures, ABC `isinstance` checks, and the line split for one-line
  payloads.
- **Markup:** the tag-call argument scan and the render walk compare
  borrowed type pointers (no refcount writes), `styles()` runs its plain
  case in C (1.19 → 0.54 µs), and escaping counts growth with a table sum.

### Changed

- A cookie value such as `x="a;b"` now reads as `"a` (browsers send it that
  way only when something planted it). Stario's own `set_cookie` writes
  `;` as an octal escape and round-trips as before.
- An empty path segment or host label no longer matches a `{param}`:
  `/users//posts` against `/users/{id}/posts` is 404, not `id == ""`.
- `c.req.cookies.get()` returns the default for a name that is too long or
  not Latin-1 instead of raising.
- `max_header_bytes` is capped at 2^30 (was 2^31-1).
- `Files(untrusted=True)` no longer sends `text/css`, JavaScript, wasm,
  HTML, SVG or XML media types: those files download as
  `application/octet-stream`. Serve files you trust with a plain `Files`.
- A response sent before the request body was read, to a request with
  `Expect: 100-continue`, now carries `connection: close`. Clients that
  send `Expect` (curl on large uploads, some SDKs) reconnect after an
  early 401/403/413; a handler that reads the body first is unaffected.
- `write_headers()` raises for a `Content-Length` that is not plain digits
  (`" 50"`, `"+50"`, `"5_0"` were accepted) and for two different values.
- `parse_cookie_headers` uses Stario's own scan, not
  `http.cookies.SimpleCookie`; a line that is not Latin-1 is skipped.

## 5.8.0 - 2026-11-09

### Performance

- Building and rendering `h.*` trees scales across `STARIO_THREADS` on
  free-threaded Python. Each element holds a reference to its `Tag`, and
  render increfed the tag's strings, so every thread wrote the refcounts of
  the same `h.Td` / `h.Tr` objects, and an HTML page served fewer requests
  on 2 threads than on 1. On a free-threaded build a `Tag` and its empty
  element are now immortal (Py_INCREF / Py_DECREF only read them), and so
  are its strings (interned), the `classes()` / attribute-name / `data()`
  caches and their entries, `@baked` static text, and the result of a
  `@baked` function without parameters. Render no longer takes references
  on the tree it walks. Measured on 3.14t against 5.7.0:
  - Building and rendering a 50-row table on per-thread data, on 2 CPUs:
    1.9-2.2x the throughput of one thread (was 0.3-0.45x); with
    `classes()` and attributes, 2.0x (was 0.6x).
  - A 50-row page with classes and attributes on 4 CPUs: 3.8x at 4 threads
    (was 0.36x).
  - Over HTTP, that page does 16.5k requests/s on 2 threads against 8.7k
    on 1 (was 5.7k on 2, 8.1k on 1).

  Builds with the GIL behave as before. Their single-thread timings are
  unchanged within noise, and render is about 7% faster on a small tree.
- `styles()` checks for `:;{}\` with string literals instead of a
  module-level regex (which free-threaded CPython increfs on every load).
  About 7% faster with the GIL.

### Changed

- On a free-threaded build a `Tag` and a `@baked` template are never
  freed. Create them once, at import (`Widget = Tag("my-widget")`), not per
  request. Cache entries stay bounded by the caches' caps. A Python
  subclass of `Tag` stays mortal (it works, but does not scale as well), and
  a 32-bit build makes nothing immortal.
- An `Element`, `SafeString` or `Attrs` kept in a module-level variable and
  put in every page is still increfed on each use, from every thread. For
  static fragments that every request repeats, use a `@baked` function
  without parameters or `classes()`: see `docs/free-threading.md`.

## 5.7.0 - 2026-11-08

### Added

- Windows support (x86-64, Python 3.12-3.14 and 3.14t). PyPI gets
  `win_amd64` wheels with nghttp2, Brotli 1.2.1, zstd, and zlib linked
  statically. A source build needs MSVC plus
  `scripts/build-native-deps.ps1`, which builds those libraries with vcpkg
  pinned to one commit and prints the `PKG_CONFIG` / `PKG_CONFIG_PATH`
  values for `setup.py`; `PKG_CONFIG` now names the pkg-config binary on
  every platform. On Windows:
  - The server runs one event loop on the stdlib proactor loop: there is no
    `SO_REUSEPORT`, so `STARIO_THREADS` stays at 1. Unix sockets and uvloop
    are unavailable (the `uvloop` extra installs nothing there).
  - Ctrl+Break (`SIGBREAK`) starts a graceful shutdown like Ctrl+C, since
    Windows never delivers `SIGTERM` to a console process.
  - `reuse_addr` is ignored: `SO_REUSEADDR` there lets a second socket bind
    the same port instead of rebinding past `TIME_WAIT`.
  - Winsock takes a whole send into kernel memory while the send buffer has
    room, however large: a big one-shot `respond()` to a client that is not
    reading is held by the kernel rather than aborted after `write_timeout`.
    Streamed bodies (`w.write` + `await w.drain()`, `Files`) stay bounded.
    `Files` opens files without delete sharing, so replacing a file while it
    is streamed fails until the response ends.
  - `Files` opens files in binary mode, treats directory junctions as
    symlinks, and answers 404 for names Win32 would not open as written:
    reserved characters (`<>:"|?*`, controls), a drive or NTFS stream
    colon (`C:x`, `a.txt::$DATA`), a trailing dot or space (`app.py.` would
    open `app.py`), and device names (`CON`, `NUL.txt`, `COM1`). With
    `include_hidden=False` the resolved path is checked again, so an 8.3
    short name (`GIT~1`) cannot reach a dot directory.

### Security

- `Files` checks that the file it opened is the one path resolution vetted:
  the OS's own path for the open file (Linux `/proc/self/fd`, macOS
  `F_GETPATH`, Windows `GetFinalPathNameByHandleW`) must equal the vetted
  path, so a link swapped into any component between the checks and the
  open (by a local user who can write the served tree) is a 404. Where the
  OS cannot say, the device and inode stand in. On a mismatch it resolves
  once more, so a deploy that replaces files still serves the new file.
- With `include_hidden=False`, `Files` refuses a path segment that names a
  file only through an NTFS/FAT 8.3 alias (`GIT~1` for `.git`) on Linux and
  macOS too, where an ntfs-3g, vfat, or SMB mount (or WSL's `/mnt/c`)
  answers to short names that `realpath()` never expands. A segment shaped
  like an alias must appear verbatim in its directory listing.
- On Windows, any name-surrogate reparse point (junction, WSL or container
  link), not only a symlink or junction, counts as a link for
  `follow_symlinks=False`.

### Fixed

- `Files` answers 404, not 500, for a path segment longer than 255
  characters, a path longer than 4096, or a name the filesystem rejects as
  too long (`ENAMETOOLONG`, or a name Windows cannot represent).
- A `Files` or `Assets` stream cancelled mid-read (a client reset) closes
  its file only after the worker thread's read returns. On Windows the
  close used to block the event loop on the CRT's descriptor lock, and the
  `lseek` + `read` fallback could read from a reused descriptor.
- The request body byte counter is `Py_ssize_t`, like the limits it is
  compared with; as an `int` it wrapped after 2 GiB of discarded HTTP/2
  `DATA`.

## 5.6.1 - 2026-11-07

### Fixed

- `Tag`, `VoidTag`, `Tag.__init__` and `Tag.__call__` have signatures for
  `inspect.signature` again. `Tag` became a Cython type in 5.5.0, and its
  slot methods lost their signatures, so doc tools showed `Tag` without
  arguments.
- The `prefixed()` docstring names its import path again
  (`from stario.markup.attributes import prefixed`); 5.6.0 dropped it.

## 5.6.0 - 2026-11-07

### Changed

- `Element` is a sealed Cython type. A tag call (`h.Div(...)`) returns an
  immutable `Element` with read-only fields (`tag`, `name`, `attrs`,
  `children`) instead of a `tuple` subclass. Python code cannot create one
  (`Element(...)`, `Element.__new__` and `object.__new__` raise
  `TypeError`), subclass it, pickle it, or treat it as a sequence: `el[0]`,
  `len(el)`, iteration and unpacking raise. Elements compare by identity, so
  tests should compare `render()` output. `h.Div()` with no arguments
  returns the tag's cached empty `Element`, not a `SafeString`.
- `SafeString` and `Attrs` are final Cython types instead of frozen
  dataclasses. Setting a field raises `AttributeError` (was
  `FrozenInstanceError`), and `dataclasses.replace` no longer applies. Both
  take a `str` only: a `str` subclass such as `markupsafe.Markup` is copied
  to a plain `str`, and `SafeString(5)` raises `TypeError` at once. `Attrs`
  must be empty or start with whitespace: `Attrs('id="x"')` rendered
  `<divid="x">`.
- A bad child (`True`, a tuple, an uncalled `Tag`, any other object) raises
  `StarioError` at the tag call that receives it, not later at render. The
  context names the receiving tag (`parent`). Items inside a list are still
  checked at render. In `@baked`, a static enum member child is now refused,
  as it already was outside `@baked`.
- Void elements (`h.Br`, `h.Img`, `h.Input`, ...) are `VoidTag` instances,
  so a type checker rejects children (`h.Br("x")`). The runtime check stays.
- Raw-text elements (`h.Script`, `h.Style`) refuse element children,
  because the browser reads their content as text. Numbers join the text
  around them for the early-end check.
- `render()` raises `StarioError` for a lone surrogate (U+D800 to U+DFFF).
  Before, `render()` returned it and the UTF-8 encode in `w.html` failed.

### Added

- The `Element` read API: `el.tag`, `el.name`, `el.attrs`, `el.children`,
  `el["href"]`, `el.get("href")`, `"href" in el`, and
  `el.with_attrs({...})`, which returns a copy with attributes set or
  removed (`None` / `False`). A value reads back decoded, as a browser reads
  it. `with_attrs` copies every attribute it does not change byte for byte.
- `render_bytes(*nodes)`: the markup of `render`, UTF-8 encoded in the same
  pass. `w.html` and the Datastar SSE patch helpers use it.
- `stario.markup` exports `Element`, `VoidTag` and `render_bytes`.
- `benchmarks/html/compare_versions.py` and `page_versions.py` time two
  stario builds side by side and refuse builds that render different
  markup. `compare.py` checks that every library renders the same page.

### Fixed

- A `None` or an empty `SafeString` between two text pieces of `h.Script`
  or `h.Style` split the early-end check, so
  `h.Script("</scr", None, "ipt><img src=x onerror=...>")` ended the script
  and sent the rest as HTML. Children that put nothing on the wire no longer
  split the check, inside lists and `@baked` builders too.
- Raw-text children in a list that contains itself crashed the process
  (unbounded C recursion). Past 1000 levels they raise `StarioError`.
- A custom raw-text tag with an upper-case name
  (`Tag("STYLE", raw_text=True)`) never matched `</style` in its check.
- A tag call read the keys and values of an attribute mapping through
  borrowed pointers while the attribute-name validator ran Python code.
  Another thread that changed the dict then could make the call write freed
  memory into the page, or crash; `data()` and `aria()` had the same flaw.
  Mappings are now walked with strong references, and a mapping that
  changes during the call raises `RuntimeError`. Under free threading,
  render reads lists the same way, and the attribute caches read with
  `PyDict_GetItemRef` and never replace an entry.

### Performance

- `classes()`, `data()`, `aria()` and `prefixed()` run in Cython, and
  `classes()` also caches calls with `None` or `False` tokens. A tag call
  writes its attributes into one string and keeps its own argument tuple as
  the children. Render writes UTF-8 straight into one buffer. On the
  50-row page of `benchmarks/html/compare.py` (Python 3.14), a tree built
  per request takes 44 µs, down from 101 µs (Jinja2: 118 µs), and the
  `@baked` version takes 22 µs, down from 39 µs. A 100-row page builds and
  renders to bytes in 133 µs, down from 223 µs (on 3.14t: 146 µs, down from
  252 µs).

## 5.5.0 - 2026-11-06

### Fixed

- An HTTP/2 exchange whose response was cut off by the client is returned
  to the pool again. Two cases skipped it: a handler answering a stream the
  client had already reset (the 500 for a `ClientDisconnected` raised from
  a body read, or a handler catching its cancel and still responding), and
  any response in flight when the connection was lost, which is every SSE
  stream whose browser tab closes on HTTP/2. The exchange was still freed by
  the cyclic garbage collector, but held its buffers until then and cost a
  fresh allocation on the next request. Writes for a stream that no longer
  exists are now dropped.
- A lingering close (the FIN after a 413 while the client is still
  uploading) no longer waits forever on a peer that stops reading: the
  socket is closed after the linger window, and aborted one window later
  if `close()` is still waiting for the peer to take the buffered response.
- One connection raising inside the timeout sweep no longer leaves the
  other connections unchecked or stops the sweep until the next connection
  opens.
- `stario_cython.xxh64.update` refuses a non-contiguous memoryview instead
  of hashing the underlying buffer as if it were contiguous.
- A plain tuple in child position is no longer rendered as markup. Elements
  built by `h.*` are now an `Element` (a `tuple` subclass) and the renderer
  and `@baked` dispatch on that type, so a four-column database row passed
  as one child raises `StarioError` instead of writing its text to the
  page unescaped. `h.Li(*row)` keeps escaping each cell.
- `h.Script` and `h.Style` are raw-text elements: `str` children are sent
  as they are, because the browser never decodes entities inside them, so
  `h.Script("if (a < b) go()")` now works. Text that would end the element
  early (`</script`, `<!--` in a script, `</style`) raises `StarioError`;
  the check runs once over the joined children, so `h.Script("</scr",
  "ipt>")` fails like `h.Script("</script>")` does. A `@baked` parameter
  inside `h.Script` or `h.Style` is spliced verbatim too, with the same
  joined check on every call. `Tag(name, raw_text=True)` marks a custom
  raw-text tag.
- The compiled attribute-name cache and the `classes()` fragment cache
  stop filling at their cap instead of being cleared in place, and the
  name cache reads with a strong reference, so a build on one thread can
  no longer free an entry another thread is reading under free threading.
- `data.on("myEvent", …)` emits `data-on:my-event__case.camel`, and
  `data.class_("myClass", …)` emits `data-class:my-class__case.camel`
  (`__case.pascal` for PascalCase), so the browser's lowercasing of the
  attribute name no longer changes the event or class name. `data.attr`
  and `data.style` raise for a key with uppercase letters (HTML lowercases
  it; use `data.attrs` / `data.styles`), as do `data.bind(prop=…)` and
  `data.bind(event=…)` for modifier values with uppercase letters.
- An HTTP/2 request body that grows past the read limit while the handler
  is reading it is answered once, by the handler's `RequestBodyError` path
  (413 with a text body, as on HTTP/1). The protocol no longer sends its
  own empty 413 first, which left the request span marked as a failure.
- HTTP/2 writes queued behind a slow reader are compacted only once half
  of the buffer has been sent. Before, every DATA frame sent moved the
  whole unsent backlog, so a handler that did not `drain()` paid for the
  backlog size on each frame.
- A span that fails with an exception whose message is empty (`KeyError()`,
  `asyncio.CancelledError()`) is exported with status `error`, and the
  error text is the exception type name. Before, the JSON, SQLite, and
  test tracers exported it as `ok` with no error.
- `JsonTracer` and `SqliteTracer` keep spans that end while the tracer
  exits: the writer thread drains them before it stops. Before, a span that
  ended between the stop request and the join was dropped and logged as
  ended "while stopped".
- `TTYTracer` exit no longer waits forever on a terminal write that is
  stuck. The final render and the stdout/stderr drain give up after one
  second, like the render thread join.

- `set_cookie(expires="Wed, 21 Oct 2015 07:28:00 GMT")` works. The `str`
  form rejected a comma, which every HTTP-date contains. `;` is still
  rejected.
- A `Range` header with several ranges (`bytes=0-1,3-4`) is answered 200
  with the full body, as RFC 9110 14.2 allows. Before it was 416.
- `Files` no longer raises `KeyError` when two event-loop threads
  (`STARIO_THREADS` above 1) evict the same changed file from the cache.

### Changed

- HTTP/2 writes one buffer per send pass: every HEADERS and DATA frame
  nghttp2 produced for all streams, in order, goes to the transport in one
  `writelines`. Before, each DATA frame was its own transport call behind a
  flush of the frames before it, so a response with a body cost two writes
  (two TLS records) and a 64 KiB body cost five. Nothing is written from
  inside an nghttp2 callback any more. `benchmarks/server/inproc.py` gained
  `h2_*` cases that also print writes per request.
- Text and attribute escaping for strings with characters above U+00FF
  (CJK, emoji) runs in one C pass like Latin-1 text: a 60-character CJK
  string with `&`, `<`, `>` escapes in 0.14 µs instead of 0.42 µs; clean
  strings still return the same object.
- `STARIO_MALLOC_TUNE=0` leaves glibc's malloc thresholds alone. The
  64 MiB mmap and trim thresholds Stario sets on first use are now
  documented in `CYTHON.md`, including that the trim threshold applies per
  malloc arena (per allocating thread).
- One clock per event loop. `Connections` (one per loop) now owns the
  timeout tick: a single `loop.call_later` handle, scheduled only while a
  connection with timeouts exists, reads `loop.time()` once and walks the
  live connections in C. The `Server` no longer runs a `Date` coroutine per
  loop, and an idle loop makes no timer wakeups. The `Date` header comes
  from a per-second cache on the same object: one coarse wall-clock read
  per response, reformatted in C only when the second changed, so a busy
  loop can no longer serve a stale `Date`. The lingering-close wait and
  the HTTP/2 GOAWAY grace are deadlines on that tick instead of timers,
  so the protocol holds no `TimerHandle`. With timeouts off
  (`timeout_cleanup="off"`, the test client) a lingering close closes
  at once.
- `HttpProtocol(loop, app, tracer, compression, connections, ...)` no
  longer takes a `date_box` list; `Connections(date=...)` or
  `Connections.pin_date()` fixes the `Date` line for tests, and
  `Connections.date_line` reads it. `Connections(server_driven=...)` is
  gone: a registry always ticks itself.
- `SSE.patch_elements` documents that `bytes` and `str` are trusted HTML
  sent as they are (like `w.html`); build user text with `h.*`.
- `at.get` / `post` / `put` / `patch` / `delete` / `query` share one
  `FetchOptions` typed dictionary (`**options: Unpack[FetchOptions]`)
  instead of six copies of the option list. Calls are unchanged.
- Building an element is cheaper: `Tag.__call__` tests child types before
  the `Mapping` check, inlines the `str` attribute path, and builds its
  `repr` only for errors; `classes()` checks `str` tokens first and caches
  the fragment for repeated all-`str` argument tuples; `styles()` scans
  names and values with one regex each. `escape_attribute_value` is no
  longer cached. Output is byte-identical. The 50-row page in
  `benchmarks/server/inproc.py` goes from 219 µs to 173 µs per request.
- An SSE payload with no line breaks (rendered markup, compact JSON) is
  written without being copied through the line splitter, and signal
  patches with no dotted key skip the path check.
- A full span queue in `JsonTracer` / `SqliteTracer` writes at most one
  message per second to stderr. The message carries the number of spans
  dropped since the previous one; `stats().dropped_spans` still counts
  every drop.
- A span keeps at most 1000 events. Later events are dropped and counted,
  and the span ends with the attribute `span.dropped_events` when the
  count is above zero.
- A recorded span costs less: on the in-process benchmark a traced
  plaintext request went from about 27 µs to about 9 µs on one machine.
  Span ids come from a per-thread uuid7 state with pooled `os.urandom`
  bytes instead of a process-wide lock and one syscall per id, so ids are
  monotonic within one thread only. The span lock is taken directly
  instead of through a generator, and the JSON serializer formats ids
  without `str()`.
- Internal: `RecordingSpan.mutex` is always a context manager (a no-op one
  by default) instead of `None`. `RecordingSpan.duration_ns` and the
  unused `stario._terminal.style_text` / `styled` are removed.

- `Assets.load()` reads each file once. It holds the bytes while they fit
  `max_bytes` and only fingerprints the files after that. Before, every
  file under `max_file_size` was read into memory before the budget
  applied, and every file was hashed from disk a second time. A file
  pinned by `href()` before `load()` is still verified against the disk.
- `read_form` opens a file spool only when a file part has a filename or
  carries bytes. A file input left empty (`filename=""`) counts toward
  `max_fields` like an empty field, not toward `max_files`, so a form with
  many optional file inputs still posts. Before, each empty part allocated
  and closed a spool and never counted, so an unlimited number of them was
  accepted.
- Building and rendering markup runs in C. `Tag.__call__`, the render
  walk, `escape_text`, and `escape_attribute_value` live in
  `stario_cython.markup`; `stario.markup.tag`, `.render`, and `.escape`
  re-export them. Elements, the `@baked` plan, `SafeString`, `Attrs`, and
  every error message are unchanged, and the output is byte-identical.
  On the in-process benchmark the 50-row page goes from 219 µs to 57 µs
  per request; one `h.Div("text")` goes from 0.45 µs to 0.09 µs, and the
  naive tree-per-call page now renders in the same time as a compiled
  Jinja2 template (`benchmarks/html/compare.py`: 127 µs against 121 µs).
  `Tag.empty_mode` is the name of the `empty=` setting on a tag.
- `Files.href()` builds the URL without reading the disk. Before, it
  resolved the path and checked for a regular file: about ten syscalls on
  the event loop for each call, so a page that listed 200 uploads blocked
  the loop for 2000 of them. A missing file, a directory, or an uncontained
  symlink is a 404 on GET, as before. A hidden segment still raises unless
  `include_hidden=True`.
- `Files` and `Assets` resolve the real path of the directory once, on the
  first request, not on every request. It is resolved again only when a
  served file no longer lies under it, as after a re-pointed directory
  symlink.
- `Relay` keeps the subscribers of a pattern in an insertion-ordered dict,
  so leaving is O(1) instead of a rebuild of the bucket under the registry
  lock. 2000 subscribers of one pattern leaving at shutdown no longer costs
  O(N²). Delivery order is unchanged.
- `read_form` gathers the chunks of an upload that moved to disk and writes
  them in one thread hop per 1 MiB, or at the end of the part, not one hop
  per body chunk. A 1 GB upload is about a thousand executor jobs instead
  of thousands. The `max_file_size` check runs per chunk, and a cancelled
  request still waits for the thread, as before.
- Internal: `Files` and `Assets` answer a request through one `_Mount._serve`
  pipeline (validators, `Range`, content-coding, then 304 / 416 / 206 / 200)
  instead of three copies of it. The response bytes are unchanged.

### Added

- `stario.testing.VirtualTimeLoop`: an asyncio loop whose clock advances
  only when the loop would otherwise block on a timer. `asyncio.sleep`,
  `loop.call_later`, `loop.time()` deadlines and the connection timeout
  tick all run in virtual time, with real sockets and the real protocol,
  so a 30 s timeout costs milliseconds of wall time. `tests/cython` runs on
  it through a `pytest_asyncio_loop_factories` hook.

### Removed

- `stario.http.wire`. `parse_accept_encoding` lives in
  `stario.http.compression`. `decode_path` was
  `stario_cython.exchange.decode_request_path`; `decode_method` had no
  caller.
- From `stario.http.compression`: `Compressor`,
  `CompressionConfig.make_compressor()`, `select()`, `may_compress()`,
  `merge_vary`, `brotli_decompress`, and `zstd_decompress`. The Cython
  writer encodes responses itself. `compress_bytes(config, encoding, data)`
  encodes one body for precompressed files, `Headers.unsafe_merge_vary(token)`
  replaces `merge_vary`, and the decoders are in `stario_cython.codecs`.
- `stario.datastar.format.case_modifier`, which had no caller.

## 5.4.0 - 2026-11-05

### Changed

- `RequestPolicy.max_body_bytes` (`STARIO_REQUESTS_MAX_BODY_BYTES`) is now
  the default limit for one read, not a cap for the server. A handler
  passes `max_size=` to `body()` or `stream()` to accept more or less. An
  upload route reads `await c.req.body(max_size=6_000_000)`, and every
  other route keeps the default.
- The server no longer answers 413 before the handler runs when
  `Content-Length` is above the default. The read raises 413 instead. It
  checks the declared length first, so it allocates nothing and sends no
  `100 Continue`. Only a length above 2^31-1 bytes still gets a 413 before
  the handler.
- A body that the handler does not read drains up to the default, then the
  HTTP/1 connection closes. A small declared body (256 KiB or less) still
  drains and keeps the connection.
- An HTTP/1 close while the client still sends a body is a lingering close
  (RFC 9112 9.6): the server sends FIN after the response, then reads and
  drops input for up to 2 seconds. Before, the close sent RST, and a
  browser in the middle of an upload could lose the 413 and show a reset.
- `StaticFiles` and `Assets` register only the GET route; it answers HEAD.
- A GET route also answers HEAD (RFC 9110 9.3.2). The handler runs with
  `c.req.method == "HEAD"`, and the server drops the body. Before, HEAD on
  a GET route was 405, and each route needed a HEAD twin. An explicit HEAD
  route still wins. The `Allow` header of a 405 now lists `HEAD` next to
  `GET`.
- `read_signals()` reads the `datastar` query parameter for HEAD, as for
  GET.
- A HEAD response ends at its headers (RFC 9112 6.3). The connection then
  serves the next request, and later `write()` / `end()` calls are no-ops.
  For HEAD, `c.disconnect` resolves and `c.disconnected` is true once the
  response is sent, so `c.alive()` stops an SSE handler. Before, an SSE
  handler kept running under HEAD and held a keep-alive connection.

### Added

- `stream(max_size=)` limits the total bytes of a streamed body.
- `read_signals(req, max_size=)` passes the limit to `body()`, for signals
  that carry a `FileSignal`.
- `stario.forms`: `read_form(req)` returns a `Form` with the text fields and
  the uploaded files of an HTML form. GET and HEAD read the query string.
  Other methods read an `application/x-www-form-urlencoded` or
  `multipart/form-data` body. Multipart bodies stream: each file is an
  `UploadFile` in a `SpooledTemporaryFile` that moves to disk past
  `spool_size`. Writes to disk and `await upload.read()` run in a thread,
  so the event loop keeps serving. A cancelled request waits for that
  thread before it closes the spool. `Form.get` / `getlist` / `items` /
  `as_dict` match `req.query`. `max_size`, `max_fields`, `max_field_size`, `max_files`, and
  `max_file_size` limit the body (413). A malformed body is 400, and another
  `Content-Type` is 415.
- `RequestBodyError` accepts 415.
- The test client quotes multipart names and filenames as browsers do
  (`"` as `%22`), not with backslashes. `read_form` decodes `%22`, `%0D`, and
  `%0A` in names and filenames back to `"`, CR, and LF.
- `same_origin(trusted_origins=[...])` lets a listed origin post cross-site
  (a payment return), and `same_origin(exempt=["/hooks"])` skips the check
  under a path prefix. The prefix matches the path as sent, so
  `/hooks%2Fx` (one segment for the router) is not exempt. The docstring
  now names `same_origin()` as the CSRF protection for current browsers:
  CSRF tokens would only add browsers from before about 2023.
- `stario.cookies.SignedCookie`: a cookie with a JSON payload that the
  client can read but not change. `set(w, data)` signs it with HMAC-SHA256,
  and `get(req)` returns a `SignedValue` (`data`, `issued_at`, `expires_at`,
  `age`) only when the signature is valid and the expiry, which the server
  checks, has not passed. The first of `keys` signs and every key verifies,
  for rotation. Each key is 32 bytes or more. The signing key is derived
  from the key and the cookie name, so a value cannot move to another
  cookie. A value past about 3.9 KB raises an error instead of being
  dropped by the browser. The defaults are `HttpOnly`, `Secure`, and
  `SameSite=Lax`.
- `set_cookie`, `delete_cookie`, and `SignedCookie` raise `StarioError` for a
  `__Host-` name without `secure=True`, `path="/"`, and no domain, and for a
  `__Secure-` name without `secure=True`. Browsers drop such a cookie
  without an error.

## 5.3.4 - 2026-11-04

### Changed

- The wheels ship without debug info. The extensions compile with `-g0`,
  and on Linux they link with `-s`. The cp314 manylinux aarch64 wheel goes
  from 5.1 MB to 2.0 MB, and the `stario_cython` modules go from 14.3 MB
  to 2.3 MB on disk. The source and the code that runs do not change.
- `STARIO_DEBUG_BUILD=1` builds the extensions with debug info and symbols,
  for `gdb` or `perf`. A source build without it also leaves them out.

## 5.3.3 - 2026-11-04

### Fixed

- `c.alive()` no longer leaves callbacks on the app's shutdown future. Each
  scope read `app.shutdown`, which is a new `asyncio.shield`, and a shield
  that stays pending keeps its callbacks on the shared future until
  shutdown: two for each request on Python 3.14. A server that streamed
  many SSE requests grew in memory for its whole life. `c.alive()` now
  hooks the loop's shutdown future directly; a done-callback cannot cancel
  it.
- `app.shutdown` no longer uses `asyncio.shield`. On Python 3.14 a shield
  leaves a callback on the shared future even after it is cancelled, so
  `asyncio.wait_for(app.shutdown, delay)` leaked one callback for each
  call. `app.shutdown` now returns a Future linked to the loop's shared
  one. Cancelling it still leaves the shared future alone, and the link
  unhooks itself when it completes or is cancelled.
- The `App.shutdown` docstring says that a pending link keeps one callback
  until shutdown, so a loop that waits on each pass reads `app.shutdown`
  once, before the loop.

## 5.3.2 - 2026-11-04

### Changed

- The `server.shutdown` span names each task that the drain cancels. Each
  cancel is a `server.shutdown.task_cancelled` event with `task.name`: the
  name given to `create_task`, else the coroutine's `__qualname__`. A stuck
  request handler shows the handler's own name. `create_task` and the
  request path do not change; the name is read only at cancel time.
- With `STARIO_THREADS>1`, each worker thread hands its cancelled tasks to
  thread 0. Thread 0 records them on `server.shutdown` with `server.thread`,
  and `server.shutdown.cancelled_tasks` counts every thread.
- `TestClient` exit opens `server.shutdown` before the drain, the same order
  as `Server`. A bootstrap run uses its own shutdown span; a built `App`
  gets a new `server.shutdown` span. Tests can assert on the cancel events
  with `client.tracer`. With `owns_shutdown=False` there is no span.
- `TestTracer.has_open_spans()` takes `besides=` to skip one span id.

## 5.3.1 - 2026-11-04

### Fixed

- `Match.pattern` and `Match.params` have type annotations. Before, a
  type checker saw `c.match.params` as unknown, and pyrefly and ty
  reported it as a missing attribute. The `stats` slot of a static
  mount has an annotation too.

### Changed

- Type checks run with pyrefly instead of pyright.

## 5.3.0 - 2026-10-29

### Added

- `JsonTracer` writes to a file. `JsonTracer(path=...)` opens the file on
  enter in append mode — one JSON object per line, the same NDJSON that
  went to stdout — creates missing parent directories, and closes it on
  exit. Enter and exit again appends to the same file. `output` and `path`
  cannot both be given. `STARIO_TRACERS_JSON` is the environment form:
  `STARIO_TRACER=json` with `STARIO_TRACERS_JSON=/var/log/app/spans.ndjson`
  writes there instead of stdout; unset or empty keeps stdout.

### Deprecated

- `SqliteTracer` and `STARIO_TRACER=sqlite` are deprecated and will be
  removed in 6.0. Constructing the class warns with `DeprecationWarning`;
  the environment path writes one line to stderr. Migrate with
  `STARIO_TRACER=json` and `STARIO_TRACERS_JSON=<path>`, then query the
  NDJSON file with DuckDB `read_json` or the SQLite JSON functions.

## 5.2.1 - 2026-10-29

### Changed

- The TTY tracer has a calmer layout. Attributes print as `key=value`.
  Keys with the same dotted prefix share one row under a dim label
  (`compression  zstd_level=3 gzip_level=1`). A `*_bytes` value prints as
  `10MiB`, a boolean as `true`/`false`, and a path in the home directory
  starts with `~`. Each span line has one right-hand column, the duration
  (`7.3ms`, `28.26s`). The start offsets and the trace id tail are gone.
  The status code follows the request name. A child connector shows the
  child's status (`├─` done, `├×` failed, `├⠋` running). A child that took
  half of its root or more has a bold duration. Lines stop at 100 cells on
  a wide terminal. Below 50 columns, a root has no time prefix and a group
  label goes on its own row. A tree gets a blank line before and after it;
  one-line requests stack like an access log. `http.route` is hidden when
  it repeats the path.
- The TTY tracer works on every terminal theme and font. It uses only the
  eight base colors plus bold and dim. Dim marks structure (time, keys,
  rails) and never names, values, durations, or tracebacks. The glyphs come
  from the WGL4 set that every common monospace font has (`×` for a failure,
  `○` for waiting, `!` for an orphan), except the braille spinner. A stream
  that cannot encode UTF-8 gets an ASCII set (`*`, `x`, `|-`, `` `- ``).
  `STARIO_TRACERS_TTY_ASCII=1` forces the ASCII set and `0` forbids it;
  `TTYTracer(ascii=...)` does the same in code. `TERM=dumb` turns off color
  and the live footer.
- `server.startup` no longer records `server.listen_balance`; more than one
  `server.threads` always means `SO_REUSEPORT`. `server.threads_requested`
  is recorded only when it differs from `server.threads`.

## 5.2.0 - 2026-10-25

### Changed

- `string_literal` escapes `<` as `\x3c`, so its result is safe inside a
  `<script>` element and an HTML attribute — user text passed to
  `SSE.execute_script` or an action expression can no longer close either
  early.
- `TestClient` exit now matches the server's graceful shutdown: it signals
  `app.signal_shutdown()` before draining, so `while not app.shutting_down`
  work loops stop, and cancels tasks still pending after `shutdown_timeout`
  (default 5 s, like `STARIO_GRACEFUL_SHUTDOWN_TIMEOUT`; `None` restores the
  old wait-forever behavior). `drain_tasks(timeout=)` takes the same value.
- The examples use page classes — one `@dataclass(frozen=True, slots=True)`
  page per screen whose fields are its dependencies, `register(app)` wires
  each route to a method, and commands reply before they change state and
  publish on a `Relay[dict]`.

## 5.1.1 - 2026-10-24

### Added

- `stario_cython.codecs.brotli_decoder_version()` reports the linked
  libbrotlidec as `(major, minor, patch)`.

### Fixed

- Wheels bundle Brotli 1.2.1. The decoder in 1.0.3 through 1.2.0 writes
  out of bounds on a crafted stream (CVE-2026-111497). Source builds reject
  a `libbrotlidec` in that range. `STARIO_ALLOW_OLD_BROTLI=1` is only for a
  distro package that backports the fix without changing its version.
  Request bodies stay as the client sent them. `brotli_decompress`,
  `BrotliDecoder`, and `TestClient` are the paths that decode Brotli.

## 5.1.0 - 2026-10-20

### Added

- `set_codec(encode, decode)` takes two functions, e.g.
  `set_codec(orjson.dumps, orjson.loads)`.
- `ServerConfig(max_connections=)` / `STARIO_MAX_CONNECTIONS`. Over the cap,
  cleartext gets `503`, TLS is closed. The cap is split across worker loops.
- `relay.subscribe(..., maxsize=, latest=)` bounds the inbox (drop oldest, or
  newest per subject); drops count in `sub.dropped`. Default stays unbounded.
- Middleware `same_origin()` (403 for cross-origin unsafe methods via
  `Sec-Fetch-Site`/`Origin`) and `security_headers()` (nosniff, frame,
  referrer, optional HSTS).
- `SSE.ping()` heartbeat comment; `event_id=` and `retry=` on SSE events.
- `Files(..., untrusted=True)`: `CSP: sandbox` on every response, and
  `content-disposition: attachment` for HTML, XML, SVG, and JavaScript.
- `CompressionConfig(stream_window_log=)` / `STARIO_COMPRESS_STREAM_WINDOW_LOG`:
  a smaller encoder for streamed `write()` responses. Default `None` (as
  before). `16` cuts an idle stream to ~110 KiB (zstd) from ~3.6 MiB, but
  whole-document repaints larger than the window send far more bytes.

### Changed

- Signal names pass to Datastar unchanged; the snake_case rule and the
  `__case.snake` modifier are gone. `data.signal`/`computed`/`bind` render
  Datastar's value form. Dotted keys in `data.signals()` and
  `SSE.patch_signals()` are nested paths.
- `set_cookie` / `delete_cookie` default to `httponly=True`.
- Routes freeze after bootstrap: `app.add`/`use`/`not_found`/
  `method_not_allowed` raise `StarioError`.
- `read_signals` raises `RequestBodyError(400)` for invalid signals, so the
  client gets `400`, not `500`. `RequestBodyError` accepts `400`.
- A handler failure is recorded once: on the span, or in the `stario.http`
  log when there is no span.
- The TTY tracer is rewritten: finished requests print as trees, open
  requests repaint in a live area.
- `build-native-deps.sh` checks a pinned SHA-256 for each tarball.

### Deprecated

- A codec object in `set_codec`, `JsonCodec`, `StdlibJsonCodec`, and
  `default=` on `dumps()`/`dumps_bytes()`. Removed in 6.0.

### Fixed

- HTTP/2: a response stalled by flow control is reset after
  `write_timeout`. It could pin the stream and handler forever.
- HTTP/2: `c.disconnect`/`c.disconnected` follow the stream, so a reset
  stream ends its own `alive()` only.
- Shutdown no longer hangs on a client that stopped reading.
- A small request body sent slowly uses `body_timeout`, not
  `header_timeout`. A stalled one gets `408`.
- A kept `c` no longer keeps the closed connection and its buffers alive.
- `respond()` copies a mutable body when custom headers are set.
- `c.alive()` swallows only its own cancel and does not cancel a task that
  is already unwinding.
- A handler that returns without a response after its client left aborts
  quietly (`request.client_left` on the span), not with a `500`.
- `Files`/`Assets` open files in a worker thread, not on the event loop.
- A failed input-buffer resize closes the connection instead of dropping
  bytes.
- Telemetry no longer raises on NaN or infinite span attributes.

## 5.0.4 - 2026-10-13

### Changed

- Content negotiation now prefers `zstd` over `br` for dynamic and streamed
  responses when the client weights both equally. zstd is within ~8% of brotli
  on wire size at a fraction of the encode CPU, which matters per request and
  per SSE event. Precompressed `Assets`/`Files` replies still prefer `br`:
  those bytes are encoded once at load, so only wire size counts.
  The tie-break order is configurable through `CompressionConfig(preference=…)`
  or `STARIO_COMPRESS_PREFERENCE` (comma-separated names; unlisted encodings
  fill in the default order). `negotiate_content_encoding` takes a
  `preference` argument for the order.

## 5.0.3 - 2026-10-13

### Added

- `at.query(...)` builds `@query(...)`, the Datastar 1.0.4 action that sends a
  `QUERY` request with signals in the body. `Route("QUERY", ...)` and
  `read_signals` already cover it.

### Changed

- `ModuleScript()` now defaults to the Datastar 1.0.4 bundle
  (`@v1.0.4/bundles/datastar.js`). Vendored copies in the examples and in
  `stario-create` moved to 1.0.4 as well.

## 5.0.2 - 2026-10-13

### Changed

- `xxhash` is no longer a dependency. Asset fingerprints come from
  `stario_cython.xxh64`, a small compiled xxHash64 module that keeps the same
  digests. The runtime has no Python package dependencies.

## 5.0.1 - 2026-10-13

### Changed

- `typing_extensions` is no longer a dependency. `_is_relative` uses
  `typing.TypeGuard` (stdlib since 3.10) instead of `TypeIs` (3.13+).
  The runtime depends only on `xxhash`.

### Fixed

- A handler that streamed a body and returned without calling `end()` now
  finishes the response cleanly instead of aborting the connection mid-body.
  One-shot `SSE` writes (`sse.navigate(...)`, `sse.patch_elements(...)` as the
  last handler statement) work again as they did in 4.x. The 500 path still
  applies only when the handler never sent anything, and a handler that fails
  after headers still aborts.

## 5.0.0 - 2026-10-12

### Breaking changes

- Cython llhttp/nghttp2 is the production HTTP runtime. The Python httptools
  protocol is gone. `serve()` runs the compiled protocol.
- **Stario is a compiled package.** PyPI ships wheels for Linux (x86_64,
  aarch64; glibc) and macOS (arm64) on CPython 3.12–3.14 and 3.14t, with
  nghttp2, Brotli, and zstd bundled. Other platforms build from the sdist and
  need a C compiler, `pkg-config`, and the nghttp2 (1.66+), Brotli, and zstd
  development packages. Windows and musl are not supported. An older distro
  nghttp2 that carries the security backports builds with
  `STARIO_ALLOW_OLD_NGHTTP2=1`.
- `stario_cython.request` is gone; import `Request` from `stario.http.request`
  (typing) or `stario_cython.exchange`.
- `Headers`, `ParsedQuery`, `ParsedCookies`, and `Request` are typed as the
  concrete Cython classes (`stario_cython/*.pyi`), so `Headers()` /
  `ParsedQuery(b"")` / `Request(...)` type-check.
- **`c.req.headers` is a read-only `RequestHeaders`**, and is typed that way
  (it was typed as `Headers`, so `set()` / `add()` type-checked and then
  raised). `Request(headers=...)` accepts `Headers` or a mapping and stores a
  `RequestHeaders`; build one directly with `RequestHeaders(...)`
  (`stario.http.headers`). `req.headers` can no longer be reassigned.
- `stario.testing.harness.TestRequest` is gone: `TestClient` and test helpers
  build the production `Request`.
- Removed the APIs deprecated in 4.2.0:
  - `UrlPath` / `as_target`. Pass `/path` or `//host/path` strings, or use
    `Route`. `app.use` / `not_found` / `method_not_allowed` take `str` only.
  - `app.get` / `app.post` / `app.handle` / … and `Route.get` /
    `Route.query` / …. Use `app.add(Route("GET /"), handler)`.
  - `at.fetch`. Name the verb at the call site: `at.get(route.href())`,
    `at.post(route.href())`.
  - `stario.staticassets` (`AssetManifest`, `StaticAssets`). Use `Assets` /
    `Files` and `await attach(app)`.
- `App.on_error` and exception-type mapping are gone. Uncaught handler
  exceptions are logged. If the handler sent nothing, the framework writes
  **500**; a response already on the wire is not rewritten. Handlers must
  write a complete response (`respond` / `end`) or use
  `stario.http.middleware.catch_errors` to map app exceptions.
- **`HttpException` removed.** Body read failures raise `RequestBodyError`
  (408/413). Map them with `catch_request_body_errors()` or custom middleware.
- Route handlers must be `async def` (or a callable whose `__call__` is async).
- The HTTP protocol schedules `find_handler` then `create_task(handler(c, w))`
  instead of `create_task(app(c, w))`. Trailing-slash 308 is written inline in
  the Cython protocol (no handler task).
- **`c` / `w` belong to one handler call.** Each dispatch gets a fresh handle
  (one object is both `c` and `w`). Once the handler has returned and the
  response is complete, the handle is finished: `respond()`, `write()`,
  `write_headers()`, and `w.headers` raise `StarioRuntime`; `end()` /
  `abort()` are no-ops; `req`, `match`, `state`, `span`, and `status_code`
  still describe that request. A `c.req` (or its headers, query, cookies)
  kept past the handler keeps its own data. Its body is still readable if the
  handler read it, otherwise `body()` raises `StarioRuntime`.
- **Paths follow RFC 3986 / RFC 9112.** Routing splits the raw path on `/`
  and percent-decodes each segment, so `%2F` is data inside one segment and
  params are fully decoded (`/files/a%2Fb` → `name="a/b"`, `%252F` →
  `"%2F"`). `req.path` is the fully decoded path and the new `req.raw_path`
  is the path as sent. `find_handler(host, path, method)` takes the raw path.
  Dot segments (`.`, `..`, `%2E` forms) 308 to the normalized path, like a
  trailing slash. 400 (in order, keep-alive preserved, HTTP/2 stream only)
  for a malformed `%XX`, invalid UTF-8, a decoded control byte, a `#`, or
  `*` with any method but `OPTIONS`. `OPTIONS *` answers 204. HTTP/1
  absolute-form (`GET http://host/path`) routes on its path and uses the URI
  authority as the host. Route patterns reject `.` / `..` segments.
- 204 and 304 responses no longer send `Content-Length` (or `Content-Type`).
  `respond()` / `write_headers()` reject statuses outside 200–599.
- **Pipelined errors keep response order.** A protocol error (bad request,
  429 over the pipeline cap) behind in-flight pipelined requests is written
  only after their responses, then the connection closes. Keep-alive 413/431
  are answered in order like any response. Previously the error could be
  read as the answer to an earlier request whose handler still ran.
- **Upload backpressure before the body is read.** If a handler has started
  but not asked for the body, HTTP/1 reading pauses after 64 KiB instead of
  buffering up to `max_body_bytes`; the declared `Content-Length` is only
  reserved once `body()` reads it. HTTP/2 holds that stream's WINDOW_UPDATE
  instead of pausing the socket, so one slow consumer no longer stalls
  other streams.
- **HTTP/2 graceful drain.** Shutdown sends GOAWAY with the last processed
  stream; in-flight streams finish, new ones are refused, and the connection
  closes when nghttp2 is done (also after a client GOAWAY).
- **The CLI is gone** — `stario serve`, `stario watch`, the
  `[project.scripts]` entry point, and the `watchfiles` dependency. Run the
  app with `python -m …` under `asyncio.run(serve(bootstrap))` (or
  `uvloop.run`); use an external reloader such as
  `uvx watchfiles 'python -m app.main' app/` in development.
- `serve(bootstrap, *, config=None, tracer=None)` is the only server entry
  point: `Server.run()`, `Server.loop_runner()`, and the `**options` keyword
  form are gone. `config=None` reads `STARIO_*` via `ServerConfig.from_env()`;
  a passed config is used as-is — no merging. `tracer=None` reads
  `STARIO_TRACER` via `tracer_from_env()` (now in `stario.telemetry`) and
  scopes the tracer to the call.
- `STARIO_LOOP` / `ServerConfig.event_loop` are gone. Worker threads
  (`STARIO_THREADS>1`) create the same loop class as the loop running
  `serve()`, so `uvloop.run(serve(bootstrap))` gives uvloop workers.
- `stario.responses` is gone: the response helpers are `Writer` methods —
  `w.text`, `w.json`, `w.html`, `w.redirect`, `w.empty`. `w.json` honours
  `stario.json.set_codec`; `JsonValue` moved to `stario.json`. The root
  exports `h` (`stario.markup.html`), `classes`, `ServerConfig`, `JsonValue`;
  the documented handler import is
  `from stario import App, Context, Route, Span, Writer, h`.
- `Writer.write_headers` lost the `body=` keyword. HEAD is automatic: the
  declared `Content-Length` keeps the GET entity size and the body is dropped.
- `catch_request_body_errors` / `respond_request_body_error` are gone. The
  server answers `RedirectException` (3xx) and `RequestBodyError` (413/408)
  itself when no response has started; a 408 carries `Connection: close`.
- **Middleware composes at compile time.** `app.use` and `app.add` work in
  any order (the late-`use` error is gone), and scope middleware now also
  wraps the 404/405 answers under its prefix — including the defaults.
  An app that wrapped `not_found` in middleware by hand now runs it twice:
  drop the manual wrap.
- **`TestClient` runs the production protocol.** Each request becomes
  HTTP/1.1 bytes fed to the real `HttpProtocol` on an in-memory transport —
  routing, 308/400 answers, framing, compression, and the request span are
  the server's own. `App.__call__`, `stario.testing.harness`,
  `stario.testing.dispatch`, and `stario.testing.transport` are removed;
  unit-test a handler with your own doubles or go through `TestClient`.
  `requests=` (a `RequestPolicy`) sets server limits; a `timeout` hangs up
  and cancels that handler; leaving `client.stream(...)` disconnects and
  `c.disconnected` / `c.alive()` see it; protocol-answered spans are named
  by method (a 308 by the route it lands on).
- `python -m stario_cython` / `stario_cython.serve` are gone; `serve()` is
  the only entry point. `STARIO_CYTHON_TIMEOUTS` /
  `STARIO_CYTHON_TIMEOUT_SWEEP` are gone — a `Connections` registry sweeps
  timeouts from the Server's Date tick (`timeout_cleanup=` on `HttpProtocol`
  for direct use).
- Idle keep-alive connections hold ~8 KiB instead of ~69 KiB (the read
  buffer is no longer zero-filled).
- Each header field counts 32 bytes toward `max_header_bytes` (RFC 7541
  §4.1), bounding the field count. `Host: example.com.` matches
  `example.com`. A failure while starting a handler (e.g. a tracer error)
  answers 500 instead of stalling the connection.

### Added

- `run_app` / `AppRun` (`stario.http.bootstrap`, exported from
  `stario.http`): the single app lifecycle. `Server.serve` and the test
  `aload_app` both run on it — one `server.startup` span, one
  `server.shutdown` span, same drain.
- `ServerConfig.pin_threads` / `STARIO_PIN_THREADS=1` (opt-in): with
  `STARIO_THREADS>1` each worker pins to one allowed CPU on Linux. Off by
  default — threads a pinned worker spawns inherit its mask.

- Native `zstd` on the Cython writer (`libzstd`), negotiated
  `br` → `zstd` → `gzip` like Python `CompressionConfig`. Wheels bundle
  libzstd; source builds need `libzstd-dev` (or `brew install zstd`).
  `Files` / `Assets`, TestClient, and `CompressionConfig` use the same
  libbrotli / libzstd via `stario_cython.codecs`. The Python `brotli`
  and `zstandard` packages are no longer dependencies.
- `await w.drain()` — write-side backpressure for streaming handlers.
  `write()` never blocks; `drain()` waits while the transport has paused
  writing or an HTTP/2 stream has more than 256 KiB of unsent DATA, and
  returns immediately once the client is gone or the request has finished.
  `Files` / `Assets` await it after each chunk, so a slow client no longer
  makes the server read a whole file into memory. TestClient's writer and
  the `Writer` protocol have it too.

- `RequestPolicy.write_timeout` / `STARIO_REQUESTS_WRITE_TIMEOUT` (default
  30s): a connection whose output stays stuck that long is aborted (see
  Fixed).
- `STARIO_THREADS` — opt-in worker count (`1` default). `N>1` runs N
  event-loop threads, each a full `create_server` on the same TCP port
  via `SO_REUSEPORT` (thread 0 also owns signals and shutdown). The
  kernel load-balances new connections. `STARIO_LOOP` is resolved once
  and audited per thread. If `SO_REUSEPORT` cannot share the listen
  address (Unix sockets on many kernels, Windows), Stario stays at one
  thread. Requires free-threaded Python 3.14t unless
  `STARIO_THREADS_ALLOW_GIL=1`. See `docs/free-threading.md`.
- `stario.http.middleware.catch_errors` — wrap handlers so listed exceptions
  become HTTP responses when nothing was sent yet. Presets:
  `catch_request_body_errors()` and `respond_request_body_error`.
- Cython HTTP/2 via nghttp2 on the same connection class. Switch once per
  socket (TLS ALPN `h2` or the cleartext connection preface). Responses go
  out as frames, not HTTP/1.1 text.
- Direct TLS: `ServerConfig(ssl=…)` or `STARIO_SSL_CERTFILE` /
  `STARIO_SSL_KEYFILE`. Context is TLS 1.2+ with ALPN `h2`, `http/1.1`.

### Fixed

- HTTP/1 keep-alive is stored only on the request exchange. A 413/431
  that still needs the value after the exchange recycles snapshots it
  first, so recycle cannot flip a `Connection: close` request back to
  keep-alive.
- Recycle uniqueness uses the 3.14 unique-ref API (else `Py_REFCNT`)
  and a thread-local retained-copy counter, so free-threaded workers do
  not race a process-global increment.

- HEAD requests with `Accept-Encoding` no longer get a compressed body
  after the headers (which desynced keep-alive).
- HEAD responses carry the same fields as GET (RFC 9110 §9.3.2): a
  streaming handler no longer answers HEAD with `content-length: 0`, and a
  compressible `respond()` gets GET's `Content-Encoding` and `Vary`. HEAD
  omits Content-Length when GET's is only known by producing the body.
- A client that stops reading no longer keeps its connection and buffered
  responses forever. Timeouts used a graceful close that waits for the
  write buffer to drain, and pipelined requests kept being answered into
  it. Output stuck for `write_timeout` now aborts the connection, and
  pipelined requests wait while writes are paused.
- HTTP/2 idle and header timeouts send GOAWAY (last processed stream)
  before closing. A server-side failure on one stream (dispatch error,
  rejected response headers) resets that stream instead of closing the
  connection.
- `Headers({...})` encodes `str` keys and values and raises `TypeError` for
  other types; it read the `str` object's memory as bytes before.
- The TLS handshake times out after `header_timeout` instead of asyncio's
  60s.
- `set_cookie` rejects an invalid `samesite` (it could inject cookie
  attributes) and emits through the validating header API.
- `write()` past a declared `Content-Length` raises `StarioRuntime` before
  sending anything; previously the extra bytes went out and corrupted the
  next response on the connection.
- HTTP/1 chunked trailers are dropped (RFC 9110 §6.5) instead of being
  merged into `c.req.headers` after the handler started.
- HTTP/2 copies a caller's `bytearray` passed to `write()` / `respond()`;
  mutating it afterwards no longer changes what is sent.
- HTTP/2 `end()` no longer cancels a handler that keeps running after it,
  and a client `RST_STREAM` is not echoed back.
- A pipelined request trickling its headers now hits the header timeout
  after the earlier response finishes (it used to get no deadline).
- HTTP/1.0 requests with `Transfer-Encoding` close after the response
  (RFC 9112 §6.1).
- `Headers.unsafe_*` raise `TypeError` for non-`bytes` arguments instead of
  reading invalid memory. `memoryview` bodies must be flat, contiguous
  bytes (`itemsize` 1, one dimension); others raise `TypeError` before
  anything is sent.
- Streaming to an HTTP/1.0 client without `Content-Length` sends a
  close-delimited body with `Connection: close` instead of chunked framing
  the client cannot parse.
- Chunked and gzip writes accept `memoryview` parts, and gzip handles
  inputs over 4 GiB.
- HTTP/2: client PINGs no longer keep an idle connection open; a stream
  whose response is done but whose request body is still open is reset
  (`NO_ERROR`) once the handler finishes; paused streams no longer let the
  connection window grow past its limit; fatal protocol errors flush the
  GOAWAY before closing; exceptions in header/data callbacks reset the
  stream instead of being ignored.
- HTTP/2 drain is two-phase: a shutdown-notice GOAWAY and PING, then the
  final GOAWAY on the PING ACK (or after 1 s), so requests in flight are
  not refused.
- HTTP/1: bare CRLFs between requests no longer keep an idle connection
  open.
- A body `stream()` or `body()` call that outlives its request raises
  `StarioRuntime` instead of reading the next request's body on the
  pooled exchange.
- Failures swallowed inside the server (nghttp2 callbacks, dispatch,
  exchange allocation, tracer spans, protocol error responses) are logged
  with tracebacks.
- A `%00` (or bare NUL) in the query is answered 400 like one in the path;
  it used to become a 500. A hand-built `ParsedQuery` decodes `%00` like
  `urllib.parse.unquote_plus`.
- `RequestHeaders.get()` / `getlist()` return the default for a name no
  request can carry, matching `in` (was `ValueError`).
- `app.add` no longer recompiles the router on every call; the first lookup
  compiles once and `aload_app` / `Server.serve` compile eagerly at startup
  (3000 routes: ~20 s → under a second).
- Handler tasks honour `loop.set_task_factory`; the default path still
  builds the `Task` directly.

### Changed

- `find_handler` walks a compiled trie with no cache in front. A static
  route returns a prebuilt `(handler, route, Match)`; a parameterized route
  allocates one `Match`. Exact hosts have their own path trie. One cursor
  walks the trie, one segment per node, so route insertion order never
  changes a match.
- Handler-task finish is `stario.http.invoke.on_handler_done`: log, write 500
  if nothing was sent, abort if a body was started but not finished, close
  the span. No auto-`end()`. A write-then-raise still logs (`Handler failed`);
  the response already on the wire is not rewritten.
- Every request that writes an HTTP status gets a started-and-ended span:
  handler responses, trailing-slash 308, and protocol 400 / 413 / 431 / 429
  / 503. Protocol outcomes are not `fail`ed. `NoOpSpan` still skips start/end.
  Matched routes rename the span to `Route.pattern` and set `http.route`.
- Cython GET path: skip upload state when there is no body (`mark_nobody`),
  and arm idle timeouts on the Date-tick sweeper instead of `loop.time()`
  per keep-alive request.
- Cython uploads: Content-Length bodies ≤ 256 KiB dispatch after the
  message is complete (`body()` is already bytes). `stream()` with a known
  Content-Length yields `min(length, 256 KiB)` instead of a fixed 64 KiB.
- HTTP/2 POST without Content-Length is END_STREAM-delimited (like H1
  chunked). Recycle clears nghttp2 stream user_data. Duplicate `:method` /
  `:path` / `:authority` are RST; `:authority` and `Host` must be equal.
- `ParsedQuery` first read fills a C name/value span table. HTTP/1 stays on
  [llhttp](https://github.com/nodejs/llhttp).
- HTTP/2 receive window is 1MiB per stream / 4MiB per connection. RST-stream
  flood is rate-limited. Header budget 431 / body 413 apply per stream.
- Cython request headers are a standalone read-only arena view (no unused
  `Headers` pair list). Timeout cleanup is chosen in `HttpProtocol.__init__`
  (`timeout_cleanup=`, env as default). Cookie `as_dict()` is cached. H1/H2
  methods share one byte table. Compressibility uses the Python helper.
- `stario.http.host.host_without_port` re-exports the Cython Host parser
  so request routing and the helper agree.
- A stalled body upload raises `RequestBodyError` 408 as
  `Request timeout: body upload too slow.`

### Performance

- `Relay`: a cross-thread `publish` hops to the owning loop only while a
  `receive()` is blocked, once per burst — 20,000 messages cost a handful of
  `call_soon_threadsafe` calls instead of 20,000.
- A complete Brotli body uses the one-shot encoder into a thread-local
  scratch buffer (no stream encoder per response).
- `app.tasks` is bound once per connection; `c.alive()` uses done-callbacks
  instead of a watcher `Task`.
- The timeout sweep is a C loop over one registry per event loop (was a
  Python sweep over connection attributes).

### Internal

- `exchange.pyx` is split into `.pxi` files (`path`, `query`, `cookies`,
  `headers`, `router`).
- CI runs the suite on Python 3.14t (free-threaded) and asserts the GIL
  stays off after importing the extensions.


## 4.3.0 - 2026-09-25

### Added

- `stario.serve(bootstrap, …)` — run the HTTP server on a loop you start:
  `asyncio.run(stario.serve(bootstrap, port=9000))` or `uvloop.run(...)`.
  Listen settings are keywords (`host`, `port`, `unix_socket`, …) or a
  prepared `config=`. After shutdown the coroutine finishes and the caller
  can continue. Omit `tracer` to get a TTY or JSON tracer for the call.

### Changed

- Python 3.12 and 3.13 are supported. The package requires Python 3.12 or newer.
- zstd uses the `zstandard` package on every Python. Stario no longer imports
  stdlib `compression.zstd`.
- Span and trace ids use the CPython 3.14 UUIDv7 bit layout
  (RFC 9562 Method 1) in `RecordingSpan.create`.
- `Server` raises if `unix_socket` is set and the platform has no `AF_UNIX`.
  `stario serve` / `stario watch` no longer check this before start.
- Startup span `server.event_loop` is the loop that is running, not
  `ServerConfig.event_loop`.

## 4.2.0 - 2026-09-21

### Added

- `Assets` and `Files` — a directory at a URL prefix. Call `href()` at import.
  Call `await attach(app)` in bootstrap to register GET/HEAD and load the tree.
  `register()` and `load()` stay available. `Assets` hashes names and 307s the
  logical path. Both send strong ETags, 304, and `nosniff`. Pass
  `content_types=` to add or override MIME types.
- `stario.json` — one process-wide codec for JSON responses, Datastar signals,
  telemetry, and the test client. Replace the standard-library default with
  `set_codec()`.

### Changed

- `Route` is the HTTP address: `Route("GET /home")` or
  `Route("POST", ROOM + "/send")`. After a match, read `c.match`. Matching
  lives in `stario.http`.
- Static routes hit an exact map. Parameterized routes walk a compressed trie.
  Pass `Request.host` (already folded). The matcher does not lowercase host.
- File streaming uses `os.pread` in a worker thread. The `aiofiles`
  dependency is gone.

### Fixed

- TTY tracer live footer — skip the write when text and width do not change.
  Cap the live block so erase cannot clear scrollback.
- `Assets.load()` re-hashes files already pinned by `href()`, so a same-size
  content edit is not missed.

### Deprecated

These still work. They will be removed in 5.0.

- `UrlPath` — prefer `Route` or a `/` / `//` string. `Files` and `Assets`
  take strings.
- `app.get` / `app.post` / `app.handle` and `Route.get` / `Route.post` / …
  — use `app.add(Route("GET /"), handler)`. `Route.query(path)` stays until
  5.0; `Route("QUERY /feed")` is the replacement.
- `at.fetch` — build the URL with `route.href()` and name the verb at the
  call site (`at.get(...)`, `at.post(...)`).
- `stario.staticassets` (`AssetManifest`, `StaticAssets`) — use `Assets` or
  `Files` and `await attach(app)`.

### Removed

- `c.route` (`RouteMatch`) — use `c.match` (`Match`).
- `stario.routing` — import `Route` and `UrlPath` from `stario` or
  `stario.http`.

## 4.1.1 - 2026-08-31

### Fixed

- `data.bind()` with `prop` or `event` — emit a key-only attribute. Datastar bind is exclusive (signal in the key or the value, not both); the previous form also set the value and Datastar raised `KeyAndValueProvided`.
- `data.persist(session=True)` — emit `data-persist__session` when `storage_key` is omitted.

### Added

- `data.on_intersect(..., view_transition=True)` — Datastar `__viewtransition` modifier.

## 4.1.0 - 2026-08-17

### Added

- `Route` — one HTTP method on one `UrlPath`. Declare endpoints with `Route.get` / `Route.post` / …, register them with `app.add(route, handler)`, and emit Datastar fetches with `at.fetch(route, params)`. `app.handle(method, path, handler)` and `app.get` / `app.post` stay the path + method contract. `at.fetch` reads the method from the `Route` and builds the URL with the same `href()` contract (`params`, `query=`, `fragment=`). `UrlPath` stays the method-free location for composition, `href()`, and middleware prefixes.
- HTTP `QUERY` ([RFC 10008](https://www.rfc-editor.org/rfc/rfc10008.html)) — `Route.query`, `app.query`, and `TestClient.query`. Safe and idempotent; the request body carries the query. `at.fetch` does not emit `@query` (Datastar has no such action).
- `STARIO_TRACER=module` — import the module and call `make_tracer()`. Use `module:callable` when the factory has another name.

## 4.0.1 - 2026-07-17

### Fixed

- `stario watch` on Windows — `subprocess.list2cmdline` for reload subprocess quoting; POSIX `shlex.quote` broke watchfiles spawn.

### Changed

- `debug_inspector()` — draggable signal overlay (`@baked`, yellow debug chrome, pointer capture, `data-ignore-morph`). Bottom-right only; `position=` removed. Tiles example includes it.

## 4.0.0 - 2026-06-25

Major release from 3.4. Delete old `stario-traces.sqlite3` files before upgrading — there is no in-place SQLite migration.

### Breaking changes

**Bootstrap and app lifecycle**

- `bootstrap(app, span)` — async generator with a single `yield`: startup before `yield`, teardown after.
- `App()` — requires a running event loop; exposes `shutdown` for server drain.
- `App.on_error` — handlers must be `async def`.

**Routing and URLs**

- Register full path patterns on `App`; scope middleware with `app.use(pattern, *middleware)`.
- `app.not_found(pattern, handler)` and `app.method_not_allowed(pattern, handler)` — prefix-scoped 404 / 405 handlers (inherited down the route branch).
- Build URLs with `UrlPath(...).href()` or `AssetManifest.href()`.
- `UrlPath` — typed path patterns and link generation; optional `host=` for host-aware routes (`UrlPath("/users", host="api.example.com")` or host placeholders such as `{tenant}.example.com`).

**Static assets**

- `AssetManifest(directory, …)` — scan, fingerprint, and `href()` at import time.
- `StaticAssets(manifest, …).register(app)` — serve and pre-compress in bootstrap.
- Hidden files excluded by default; pass `include_hidden=True` when dotfiles are intentional.

**HTTP exceptions and errors**

- `HttpException` — 4xx/5xx response bodies only; use `RedirectException` for 3xx and `responses.*` for 2xx.
- `RedirectException` — standalone type; `location` holds the target URL.
- Default `on_error` handlers call `responses.text` and `responses.redirect` directly.
- `ClientDisconnected` — default handler calls `Writer.abort()` (no response body).

**CLI and server configuration**

- Configure the server with `STARIO_*` environment variables — see `stario serve --help`. Stario does not auto-load dotenv files.
- `stario serve` / `stario watch` take only the app spec; `stario watch` keeps `--watch` / `--watch-ignore`.
- CLI entry point: `stario.cli.main:main`.
- Telemetry: set `STARIO_TRACER` and optional `STARIO_TRACERS_*`; construct `JsonTracer`, `SqliteTracer`, etc. directly in library code.

**Markup**

- Import HTML/SVG from `stario.markup` (for example `from stario.markup import html as h`).
- Package root re-exports framework primitives only — import `responses`, `cookies`, `Request`, and `Router` from their modules.

**Datastar**

- `from stario.datastar import data, at, SSE, read_signals, ModuleScript` — attribute and action helpers on `data.*` and `at.*`.
- One `SSE(w)` per response — create it once, then call `sse.patch_elements()`, `sse.patch_signals()`, `sse.navigate()`, and so on so the stream owns `Writer` headers and `Content-Type: text/event-stream` for every event.
- Signal names and dotted paths use Python `snake_case`; fetch options use `None` to omit.

**Telemetry**

- `Tracer` — `create(..., parent=)` and `on_end(span)`; call methods on the span handle.
- `Span.step()` for child spans; `Span.new_trace()` for a detached root; `Span.link(name, span_id, …)` for cross-span references.
- `RecordingSpan`, `NoOpSpan`, `ProxySpan`, `RecordedEvent`, `RecordedLink`, `TelemetryStats` exported from `stario.telemetry`.
- Backend env vars: `STARIO_TRACERS_SQLITE*`, `STARIO_TRACERS_JSON*`.
- `tracer.stats()` → `TelemetryStats` for sink health counters.
- Event `body` — `str`, `BaseException`, or `None`; structured data goes in attributes.
- Finished spans ignore mutations after `end()`.
- Traceback formatting: `stario.telemetry.formatters`.

### Removed

- `Router.mount`, `Router.push_middleware`, `App.url_for`, route `name=`
- `HttpException.respond()`, bundled tracer `from_env()` classmethods
- `stario init`, packaged CLI templates, CLI runtime flags (`--host`, `--port`, `--tracer`, compression, limits, timeouts, `--loop`, `--unix-socket`)
- `stario.telemetry.tracebacks`
- Flat `from stario import datastar as ds` namespace and module-level `datastar.sse.*` helpers

### Added

- `ServerConfig` and `RequestPolicy` — listen, compression, shutdown, and request limits (`stario.http.config`).
- `AssetManifest` and `StaticAssets.stats`.
- Static serving — `precompress=` codec selection, per-instance `content_types=` overrides, and `Range: bytes=…` on large streamed files (206 / 416; one range per request).
- `STARIO_REUSE_ADDR` — TCP `SO_REUSEADDR` (default `1`).
- `normalized_location` — shared redirect URL safety for `responses.redirect` and SSE navigation.

## 3.4.0 - 2026-05-27

- `STARIO_TRACER` and `from_env()` on bundled tracers — configure SQLite/JSON sinks from the environment without CLI flags.

## Earlier 3.x

- 3.3.0 — `NoOpTracer`, HTTP hot-path performance, HTML rendering internals.
- 3.2.0 — `Context.closing`, `App.wait_shutdown()`, Datastar v1.0.1 in examples.
- 3.1.0 — Datastar 1.0 compatibility, `Relay.subscribe(*patterns)`.
- 3.0.x — `App` replaces `Stario`, explicit bootstrap, `stario.datastar`, docs site at [stario.dev](https://stario.dev). See git tags for full 3.0.0 migration notes from 2.x.
