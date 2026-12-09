# Building the client: order of work and proof

The design is `docs/client-design.md`. This note says in what order it is
built, what each stage must prove before the next one starts, and the list of
wire behaviour the tests are written from.

## How the work is run

- **Tests come first, from a written list.** Section 3 below is that list.
  A behaviour is done when a test for it passes, not when the code exists.
- **A thin slice first, proven on the largest corpus we have.** Stage 1 puts
  the new request writer and response parser under `TestClient`, so Stario's
  whole existing suite checks them before any socket is opened.
- **Each stage has a gate.** The next stage starts only when the gate passes.
- **Measured from the start.** The benchmark harness exists before the code
  it measures.
- **No new runtime dependency.** The standard library, llhttp and nghttp2.
- **One branch, a draft pull request, no merge and no release without Adam.**
- **A security review and fuzzing before release,** by a reviewer that did
  not write the code.

Stages are built by sub-agents, each in its own git worktree on a branch cut
from `client-design`. The diff of a stage is reviewed and its gate is run
again by someone other than its author before it is merged into the branch.

Stario's own suite is not enough proof for `TestClient`. The first build of
stage 1 passed all 2,231 Stario tests and still broke seven app suites: the
apps assign to `client.cookies`, import `stario.testing.cookies`, send a
`host` header and expect their cookies, and read one stream in several goes.
Each of those now has a test in Stario too.

The gates are not enough proof for the wire either. Stage 1 passed both gates
three times while it still held defects that an independent reviewer then
proved: a size limit that did not bound memory, a path that could carry the
client's keys to another host, and, in the fix for a third finding, a gzip
decoder that never ended. So each stage also gets a review by a worker that
did not write it, with reproductions and a fuzz run, and the fixes are
checked by that reviewer again. Three kinds of test came out of it and are
now expected in every stage: a test of a limit measures memory, not only the
exception; a parser or decoder test feeds the same bytes whole, in parts and
byte by byte and requires one outcome; and a property test runs random
bodies through every coding.

## Stages

| # | Stage | What is built | Gate |
| --- | --- | --- | --- |
| 0 | Harness | `benchmarks/client/`: one local server (JSON, a 50 KB page, a server-sent stream; HTTP/1.1 and HTTP/2; with and without TLS) and client lanes for `httpx`, `aiohttp` and Stario. Speed, time to first byte, memory. | It runs and prints the `httpx` and `aiohttp` baseline on this machine. Done, 8 December. |
| 1 | HTTP/1.1 in memory, and `TestClient` on it | `Client`, `Transport`, `Request`, `Response`, streams, middleware, redirects, cookies, errors. `stario_cython.client`: request writer and llhttp response parser. `AppTransport` (the in-memory pair). `TestClient` rebuilt on these; its own writer and reader deleted. | Stario's existing suite passes with no test changed. The test suites of the apps in Mono pass against the branch with no app file changed (`uv run --with-editable <branch> pytest` in each app). New tests for the HTTP/1.1 rows of section 3. Lint and types clean. `import stario` loads no more than before. Done, 8 December. |
| 2 | Real connections | TCP and TLS with ALPN, the HTTP/1.1 pool, every deadline on the loop's tick, proxies (`CONNECT`, environment), decoding, limits. | Client against a Stario server on loopback, with and without TLS. Malformed responses against the parser. An opt-in run against real hosts. Done, 8 December. |
| 3 | HTTP/2 | nghttp2 client session, multiplexing, flow control, pings, `GOAWAY` and refused streams, `cleartext_http2`, `TestClient(http2=True)`. | The HTTP/2 rows of section 3. The existing suite also passes with `TestClient(http2=True)` wherever a test does not depend on HTTP/1.1 framing. Done, 8 December. |
| 4 | Free threading | State on the loop, immortal types, both closing paths, the gated test module. | The gated module passes on 3.14t. N loops through one client do close to N times the work of one. A thread-sanitizer run is clean. Done, 9 December, except the scaling bar: not resolved on a busy machine, to be run on idle cores (ideally Linux) before release. The sanitizer is clean for the client; the two server races it found are fixed. |
| 5 | Imports and memory | Untangle the import graph so the client and the server load separately. | The three budgets of the design's section 8, each as a test. Done, 9 December: budgets 1 and 3 met; budget 2 measured at 4.2 MB (3.14t 5.0) over `asyncio`, not 3 MB, and set at 5 MB (5.8 MB) with the reason in the design. No package imports its own submodules (no import cycle, so first use from many threads cannot deadlock). An idle TLS connection went from 0.32 to about 0.1 MB. |
| 6 | Speed | Tuning against the harness; client cases added to the PGO training run. | Faster than `httpx` on every line, at least level with `aiohttp` over HTTP/1.1, and no more memory than `httpx`. Done, 9 December, for speed: every line beats `httpx`, and `stario h1` beats `aiohttp` on every line. Server-sent events needed equal lanes and `iter_events` in C (`EventReader`). Client cases are in the PGO training. Memory is not met for three lines: an open HTTP/1.1 stream over TLS (127 KB against 58; asyncio's TLS layer), an open HTTP/2 stream (9 KB against 7; heap layout, nothing more is kept), and an idle connection (+0.06 MB against +0.03 to +0.05, inside the noise of `ps`). The review found a quadratic join of continuation lines (a 599-byte zstd body blocked the loop for 5 s), no limit on an event, and rules that were not WHATWG's: `iter_events` now follows WHATWG exactly with a 1 MiB limit per event. |
| 7 | Release | Documentation, changelog, a security review, a fuzz run of the response parser, the `stario-outside-api` skill in `stario-create`. | Adam. Release prepared, 9 December, on `release-5.10`: version 5.10.0, the changelog entry (`5.10.0 - unreleased`), decisions 1-8 in the design's section 11, the client audit (`client-audit`) and the fixes from its review merged, every gate run (Stario on the GIL and on 3.14t, lint, types, the 13 app suites). `TestClient` keeps the 5.9 behaviour and warns where 6.0 differs. Waiting for the security audit and for Adam: no push, tag or publish before. Still open: the `stario-outside-api` skill in `stario-create`, and stage 4's scaling bar on idle cores. |

Stage 0 runs beside stage 1. Stages 1 to 4 are in order. Stage 5 can start
once stage 1 is merged.

## Numbers so far

After stage 2, on an Apple M1, over TLS and HTTP/1.1, quick mode of the
harness (`benchmarks/client/bench.py`):

| Measure | httpx | aiohttp | Stario |
| --- | ---: | ---: | ---: |
| Small JSON, one at a time (requests/s) | 1,550 | 12,205 | 14,224 |
| Small JSON, 100 at a time (requests/s) | 537 | 20,399 | 25,383 |
| 50 KB page, one at a time (requests/s) | 844 | 8,211 | 9,584 |
| 50 KB page, 100 at a time (requests/s) | 500 | 13,592 | 15,237 |
| First byte, new connection (ms) | 2.57 | 1.84 | 1.66 |
| First byte, reused connection (ms) | 0.482 | 0.086 | 0.074 |
| Server-sent events (events/s) | 1,298,355 | 550,776 | 378,357 |
| Import, over a bare process (MB) | 5.5 | 18.2 | 7.9 |
| One idle connection (MB) | 0.05 | 0.03 | 0.32 |
| Each open stream (KB) | 60 | 356 | 360 |

After stage 3, quick mode, over TLS:

| Measure | httpx h2 | Stario h2 | Stario h1 |
| --- | ---: | ---: | ---: |
| Small JSON, one at a time (requests/s) | 1,547 | 14,908 | 12,940 |
| Small JSON, 100 at a time (requests/s) | 1,815 | 30,590 | 22,418 |
| 50 KB page, 100 at a time (requests/s) | 1,022 | 16,772 | 14,307 |
| First byte, reused connection (ms) | 0.524 | 0.065 | 0.087 |
| Server-sent events (events/s) | 721,923 | 220,884 | 365,609 |
| Each open stream (KB) | 7 | 6 | 359 |

Over HTTP/2 an open stream now costs less than with httpx. The request lines meet the speed gate already. Three lines do not meet a gate
yet and belong to stages 5 and 6: server-sent events (Stario parses every
event; the other two lanes only count lines, so the lanes are not yet doing
equal work), the memory of an idle connection, and the memory of an open
HTTP/1.1 stream, where each stream is its own TLS connection. HTTP/2 in stage
3 puts all streams on one connection.

Stage 4 (free threading), on the same M1 (4 performance and 4 efficiency
cores), Python 3.14.0t:

- **The bar.** `benchmarks/client/scaling.py` runs N loops in N threads
  through one shared client (`shared`), against a client per loop (`own`)
  and against N processes of one loop each (`procs`: nothing shared inside a
  process, so the most this machine gives N loops). Each loop calls its own
  server process. The bar: for every N, `shared` does at least 90% of the
  work of `procs`, and with 2 loops at least 1.7 times the work of one (the
  markup check's bar). A bar against N times one loop alone would measure
  the machine: in these runs even `procs` reached only 1.2 to 1.5 times one
  loop with 2 loops, because the servers, the kernel's loopback and other
  work share the same cores.
- **The request path without I/O** (`scaling.py --micro`) has no server
  and no kernel. `build_request` and the state lookup: 6.6 us before stage
  4, 2.4 us after, on one loop; 2 loops 1.9 times the work of one, 4 loops
  2.7 times.
- **The run is noisy on a busy machine.** With other work on the machine
  (load 3 to 15), one loop varied by 30% between rounds, so a 10% bar is not
  resolved: see the stage 4 report. Run it on idle cores, ideally on Linux
  (`SO_REUSEPORT` balances there, and `STARIO_PIN_THREADS` pins).
- **Review.** Four review rounds found and fixed: a leaked interned name per
  transport, a server bootstrap mark that leaked to other threads, reads and
  closes from another loop that cut short the owner's body or left a
  connection busy (network and in-memory bodies), and middleware state kept
  for good. Left as minor: a custom `Body` without `check_loop` is refused on
  every path, close included, so it is never closed. Fixed in stage 5: it is
  still never read, but `aclose`, an abort and a `stream()` exit close it.

Stage 5 (imports and memory), same M1, CPython 3.14 (3.14t in brackets),
RSS of a fresh process with its `.pyc` files written. The design's section
8 has the whole table and where the memory went:

| Measure | Before | After |
| --- | ---: | ---: |
| `import stario`, over `import asyncio` | +7.3 MB, 271 modules | -4.9 MB, 89 modules (it no longer imports `asyncio`) |
| A server's imports, over `asyncio` (`tests/test_import_memory.py`) | +7.4 MB (+9.7) | +4.8 MB (+6.2) |
| The client alone, over `asyncio` (same test) | +9.8 MB (+12.5) | +4.2 MB (+5.0) |
| An app with a running server | 34.9 MB (40.6) | 31.6 MB (36.5) |
| `TestClient` imported | 39.4 MB (45.0) | 32.6 MB (37.9) |
| Idle HTTP/1.1 connection over TLS (`tests/client/test_memory.py`) | 323 KB | 85-114 KB |
| Idle HTTP/2 connection over TLS | 346 KB | 106-124 KB |
| Idle HTTP/2 connection, cleartext | 24 KB | 23-28 KB |
| Open HTTP/2 stream, no compression | 1-4 KB | 2-4 KB |
| Harness: one idle connection (MB) | 0.29-0.35 | 0.06-0.13 |
| Harness: 100 open HTTP/1.1 streams (MB) | 35.9 | 12.2 |

The TLS rows above are stage 5's. The second review (December 2026) took
the lean TLS read buffer out again (design, section 8), so an idle TLS
connection is back at about 324 KB (HTTP/1.1) and 349 KB (HTTP/2), and 100
open HTTP/1.1 streams at 31.9 MB, on asyncio's own loop.

Speed did not move beyond the noise: `bench.py --quick` with the two
Stario lanes, three interleaved runs of each build, best of each, every
line within -2% to +4% (first byte -15% to +4%); `benchmarks/server/inproc.py`,
five interleaved runs, every case within -4% to +3% once the two noisy
cases were run again (`traced_json` -1%, `await_once` -9%).

Stage 6 (speed), same M1, CPython 3.14, full harness over TLS (`bench.py`,
5 rounds of 3 s, median; load about 2). "Before" is the branch at stage 5,
"after" is stage 6, on two runs of the same day. The `httpx` and
`aiohttp` columns are from the run after; their numbers moved less than
the spread between the two runs, except the events line, where their
lanes changed. A ratio above 1 means Stario is ahead (for times and
memory, the other library's figure over Stario's):

| Line | httpx h1 | httpx h2 | aiohttp h1 | Stario h1 before | Stario h1 after | Stario h2 before | Stario h2 after | h1 / httpx h1 | h2 / httpx h2 | h1 / aiohttp |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Small JSON, one at a time (req/s) | 1,542 | 1,572 | 12,063 | 15,043 | 15,621 | 17,033 | 16,883 | 10.1 | 10.7 | 1.30 |
| Small JSON, 100 at a time (req/s) | 521 | 1,876 | 21,588 | 31,112 | 31,970 | 40,879 | 41,271 | 61.4 | 22.0 | 1.48 |
| 50 KB page, one at a time (req/s) | 884 | 879 | 8,024 | 9,910 | 10,127 | 9,516 | 9,603 | 11.5 | 10.9 | 1.26 |
| 50 KB page, 100 at a time (req/s) | 533 | 1,071 | 13,208 | 16,535 | 16,688 | 18,160 | 18,357 | 31.3 | 17.1 | 1.26 |
| First byte, new connection (ms) | 2.50 | 4.53 | 1.88 | 1.58 | 1.58 | 1.89 | 1.90 | 1.58 | 2.38 | 1.19 |
| First byte, reused connection (ms) | 0.453 | 0.472 | 0.079 | 0.064 | 0.063 | 0.111 | 0.112 | 7.2 | 4.2 | 1.25 |
| Server-sent events (events/s) | 1,005,610 | 654,870 | 410,868 | 363,527 | 2,164,814 | 215,710 | 1,933,768 | 2.15 | 2.95 | 5.27 |
| Import, over a bare process (MB) | 5.7 | 5.6 | 18.1 | 5.0 | 3.1 | 5.1 | 3.0 | 1.8 | 1.9 | 5.8 |
| One idle connection (MB) | 0.048 | 0.032 | 0.032 | 0.080 | 0.064 | 0.080 | 0.064 | 0.75 | 0.50 | 0.50 |
| Each open stream (KB) | 58 | 6.9 | 355 | 121 | 127 | 6.4 | 9.1 | 0.46 | 0.75 | 2.8 |

What the lines say:

- **Requests and first byte.** These lines met the gate before stage 6,
  so the request path was not changed. The moves between the two runs
  are inside their spread.
- **Server-sent events.** Before stage 6 the `httpx` and `aiohttp` lanes
  only counted lines (1.33 M, 778 k and 541 k events/s on the run before).
  Now every lane parses each event to (event, data, id): the two others
  feed their library's own lines to the WHATWG decoder of `httpx-sse`
  (`EventDecoder` in `lanes.py`), and the harness checks the last event.
  With equal work and the old reader, Stario was 2.8 times behind `httpx`
  over HTTP/1.1 and 3 times over HTTP/2 (5 interleaved runs: 357 k and
  216 k against 1.01 M and 658 k). A profile put 40% of the time in
  `bytes.find`: the Python reader searched the whole buffer for
  `\r\n\r\n` once per event and copied the rest of the buffer each time.
  `EventReader` (`stario_cython.client`) searches each byte once, reads a
  piece in place and holds nothing between events: 2.19 M and 1.97 M
  events/s on the same interleaved runs, 6 and 9 times the old reader.
- **Import.** The drop from 5.0 to 3.1 MB is not stage 6's: the run before
  started on a fresh worktree with no `.pyc` files, so its child compiled
  the client. With the `.pyc` files, both trees import the client in
  4.5 MB of peak RSS over `asyncio` and `ssl`.
- **An open HTTP/1.1 stream** is a TLS connection, and Stario's costs about
  twice what `httpx`'s does. The cause is asyncio's TLS layer: one bare
  TLS connection on plain asyncio (64 of them, RSS each) costs 90 KB with
  the `SSLProtocol` stage 5 left, and 46 KB with the `ssl.SSLObject` and
  `MemoryBIO` stream that `httpx` runs on (anyio). Malloc in use per
  stream is 58 KB for Stario (plus the 256 KiB read buffer, mostly never
  touched) and 47 KB for `httpx`. A 16 KiB read buffer saved 10 KB of 126
  and was dropped. The fix is a TLS layer of the client's own on
  `ssl.SSLObject`, as anyio has; that is a security-sensitive change for
  its own stage and review.
- **An open HTTP/2 stream** went from 6.4 to 9.1 KB (`httpx` 6.9; its own
  figure read 0 to 7 KB between rounds). Nothing more is kept: tracemalloc
  lists the same allocations line by line with the old and the new reader,
  and malloc in use is the same. The 1 KB is heap layout (100 streams, 4
  runs each: 8.7 against 7.8 KB with the old reader).
- **An idle connection** is under 0.1 MB, which the harness reads with
  `ps` on macOS and calls noise.

The server did not get slower: `benchmarks/server/inproc.py`, 5
interleaved runs of each tree, best of each, geometric mean -0.1%, every
case within -2.2% to +1.2% except `sse_patch_elements_identity` (+5.3%,
with 11% spread between its own runs). No server code changed.

PGO, measured with Homebrew GCC 16 on this M1 (`CYTHON.md` has the
table): the client cases in the training make the client 2.9% faster than
a plain build (geometric mean of 28 in-process cases; best -7.7%, none
slower), against 1.3% with the server-only profile. The server cases did
not move beyond the noise.

## Wire behaviour: the list the tests are written from

Each line is one or more tests. "Refuse" means raising before anything is
sent; "fail" means `ProtocolError` and a closed connection.

### Requests

- A URL must be `http` or `https` with a host. Userinfo in a URL is refused
  (credentials belong in a header). Non-ASCII hosts are encoded with IDNA; a
  host that the two IDNA standards map differently is refused.
- With a `base_url`, a call's argument is a path under it: a scheme, `//`, a
  backslash or a dot segment is refused, and the request cannot leave the
  base origin. A caller's query is sent byte for byte.
- A multipart field name, file name or content type with a CR, an LF or a
  control character is refused.
- The exchange deadline and the idle timeout also cover sending the body.
- A method, header name or header value with a control character, a CR or an
  LF is refused. So is a path or query with a raw space or control character.
- `Host` (HTTP/1.1) and `:authority` (HTTP/2) come from the URL and cannot be
  set to another host by a header.
- A body with a known length is sent with `Content-Length`; an async iterator
  is sent chunked on HTTP/1.1 and as data frames on HTTP/2. A caller cannot
  set `Content-Length` or `Transfer-Encoding` by hand.
- `Accept-Encoding` is added unless the caller set it. `User-Agent` is
  `stario/<version>` unless the caller set it.
- No request is ever sent on a connection that has an unanswered request on
  it (HTTP/1.1).

### Responses

- A response with both `Content-Length` and `Transfer-Encoding`, with two
  different `Content-Length` values, or with a malformed chunk size fails.
  These are the request-smuggling shapes, and the parser refuses each one.
- A head larger than `max_header_bytes` fails; every byte of the head counts,
  the status line included. More than 10 interim (1xx) responses before the
  final one fail. A 1xx has no body, whatever length it declares. Chunk
  extensions longer than 16 KiB on one line fail (the second review dropped
  the bound on the size digits: leading zeros hold no memory).
- A whole body larger than `max_response_bytes` raises `ResponseTooLarge`.
  The limit counts decoded bytes and bounds memory: decoding goes in steps,
  so a small compressed body cannot expand past the limit before the check.
  A stream is decoded piece by piece and never far ahead of its reader.
- A status code below 100, a version other than HTTP/1.0 or HTTP/1.1, or a
  `Transfer-Encoding` other than a single `chunked` fails.
- `HEAD`, 204 and 304 have no body whatever the headers say. 1xx responses
  are skipped, except 101, which fails (no upgrade is asked for).
- A body shorter than its `Content-Length`, or a connection closed mid-chunk,
  fails; it is never returned as a complete response.
- Decoding handles zstd, Brotli and gzip, and a stream is decoded as it
  arrives. An unknown `Content-Encoding` is returned as it is. Concatenated
  gzip members are all decoded; bytes after the end of any coding fail.
- Trailers are read and dropped.
- Server-sent events (`iter_events`) follow the WHATWG event-stream rules
  exactly, whatever pieces the body comes in: CRLF, LF or CR ends a line
  (also split between pieces), one leading BOM is dropped, an event with
  no data dispatches nothing, an `id` with a NUL is ignored, the last
  event ID carries over. An unfinished event that holds more than
  `max_event_bytes` (1 MiB; its type, each data line plus 65 bytes, and
  the open line with its field name) fails the response; a limit below 1
  raises `ValueError`. Each byte is read once, and an idle stream holds only the
  unfinished event.

### Connections

- TLS: the certificate chain and the host name are checked, TLS 1.2 is the
  floor, SNI is sent, ALPN offers `h2` then `http/1.1`. There is no flag that
  turns checking off. A caller's context is never changed; one below TLS 1.2
  is refused; one that does not verify gives a warning. A trailing dot on a
  host is dropped for SNI and verification. An ALPN result the client cannot
  speak fails the connection.
- A response that nobody closes cannot hold its connection or stay on the
  tick: at its deadline, when it is dropped, or after
  `idle_connection_timeout` if it was never read.
- Port 0, and a host with an invisible character, are refused.
- An HTTP/1.1 connection is reused only after its response was read to the
  end and neither side sent `Connection: close`. A response that was not read
  to the end closes its connection.
- An idle connection that the server has closed is found on next use; the
  request goes out on a new one, under the retry rule of the design.
- Proxies: `HTTPS_PROXY`, `HTTP_PROXY` and `NO_PROXY` are read once when the
  transport opens. `https` targets use `CONNECT` and TLS to the target inside
  the tunnel. Proxy credentials go only to the proxy.
- Every deadline (connect, exchange, idle, ping, idle connection) fires
  through the loop's tick, never early and at most one tick late.

### Redirects and cookies

- Off by default. When on: at most `max_redirects`; when the origin changes,
  the client's default headers are not sent and `Authorization`, `Cookie`
  and `Proxy-Authorization` are dropped from the caller's; `https` to
  `http` is not followed; 303 becomes a GET; 301 and 302 turn a POST into a
  GET; 307 and 308 repeat the body only if it can be sent again.
- A `Location` with a scheme other than `http` or `https` is not followed.
- The jar stores a cookie for the host that set it, or for a parent domain
  only when the response's host is inside that domain. It honours `Path`,
  `Secure`, `Max-Age` and `Expires`. A `Secure` cookie is never sent over
  `http`, and a response over `http` cannot replace or remove one. A
  malformed attribute never raises. Cookies given on one request are sent with it and not stored.

### HTTP/2

- Server push is off. A pushed stream is reset.
- Flow control: the receive windows are raised from the 64 KiB default so a
  large body is not throttled, and a stream nobody reads stops the server at
  its window, not at the client's memory.
- `GOAWAY`: streams above the last id are retried on a new connection; the
  rest finish. `REFUSED_STREAM` is retried once. Any other reset fails that
  request only.
- When the server's stream limit is reached, a second connection opens.
- A connection with open streams that hears nothing for `ping_after` is
  pinged; no answer within `ping_timeout` closes it and fails its streams.
- Cancelling a request resets its stream and leaves the connection in use.
- Header blocks and `CONTINUATION` floods are bounded by `max_header_bytes`
  and nghttp2's own limits, as on the server.

### Free threading

See the design's section 7 and stage 4's gate.

## Checked before the work started

- One `ssl.SSLContext` shared by 8 threads on 3.14.0t: 3,200 parallel
  handshakes, no error, the GIL stayed off.
- `stario_immortalize` only acts on an object that nothing else references,
  so the client's types make themselves immortal in their own constructors.
- asyncio and uvloop loops accept an attribute. ringloop's `Loop` is a Python
  class with no `__slots__`, so it should too; that is read from its source
  and not run, because ringloop is Linux-only.
- This machine has what the Cython build needs (nghttp2 1.70, Brotli 1.2.1,
  zstd, pkg-config).
