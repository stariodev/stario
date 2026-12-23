# An HTTP client in Stario

Status: built and in 5.10.0 (December 2026), updated for 6.0. This note states the client's
public surface and the change to `TestClient`, and keeps the reasons. It
describes the code as it is. Git history keeps the build stages, the old numbers
and the first drafts. Section 11 lists what is decided. The user
documentation is on stario.dev:
https://stario.dev/docs/how-tos/outside-apis and
https://stario.dev/docs/reference/client.

## 1. The idea

Stario speaks HTTP in both directions: one HTTP core, a server and a
client, sharing headers, cookies, JSON, the compression codecs, TLS setup,
the clock and tracing.

The design had three reasons: `stario.testing` already held half a client
(HTTP/1.1 only, so no app test reached the server's HTTP/2 path); llhttp and
nghttp2 were already loaded; and outside calls cost memory (peak import cost
on top of Stario: `httpx` +5 MB, the `anthropic` SDK +68 MB).

The client feels like any other: someone who knows `httpx` reads the code
without help. Underneath, each default is a decision with a reason. The
structure comes from Go's `net/http`.

## 2. What we take from Go and from httpx

| Source | What it does | What we do |
| --- | --- | --- |
| Go | `Client` is policy. `Transport` is connections. | The same two objects, with the same split. |
| Go | `RoundTripper`: request in, response out. It must not interpret the response, follow redirects, or touch cookies. An error means "no response". | The same contract, as a function type. Client middleware wraps it, as server middleware wraps a handler. |
| Go | `Client.Timeout` covers connect, redirects and the body. Zero means none, the best-known mistake in Go clients. | One `timeout` with that meaning. The default is 30 s, never "none". |
| Go | The caller must close and drain `Response.Body`. | A response is whole by default. A stream is a context manager, so it cannot leak. |
| Go | Redirects: followed, stopping after 10 requests (so 9 redirects). `Authorization` and `Cookie` are dropped when the redirect leaves the domain. | Off by default (as httpx). When on: at most 10 redirects followed (`max_redirects`, counting redirects followed, as httpx does), the same header rule, and a function can decide. |
| Go | `Jar == nil` means no cookies. | The same. |
| Go | A request is retried only on a reused connection, when it is idempotent and its body can be sent again. | The same rule, plus HTTP/2 streams the server did not process. |
| Go | Proxies come from the environment. | The same, with `trust_env=False` to turn it off. |
| Go | HTTP/2 over TLS by default. Pings are off, so a connection can die silently. | HTTP/2 over TLS by default, pings on. |
| Go | Compression is transparent unless the caller set `Accept-Encoding`. | A known `Content-Encoding` is always decoded, as httpx does. `TestClient` already promised that. The transport adds `Accept-Encoding` unless the caller set it. |
| httpx | `Timeout(5.0)` applies to each connect, read and write. A slow drip never times out. | A total `timeout` and a separate `stall_timeout`. |
| httpx | Sync and async clients, 20+ exceptions, `Limits`, `mounts`, hooks, `auth` flows. | Async only, 5 errors, one limit, middleware in place of hooks and auth. |

## 3. Public surface

### Opening a client

```python
from stario import App, Client, Span


async def bootstrap(app: App, span: Span):
    async with Client(
        base_url="https://api.example.com", headers={"x-api-key": key}
    ) as api:
        Books(api).register(app)
        yield
```

- **One per outside service,** opened in bootstrap and passed to the objects
  that use it, like a database. Never module state, no global default. It
  is async only: a sync API would double the surface for no user we have.

### What a call may address

A client with a `base_url` talks to that origin and to nothing else:

- The argument of a call is a path, with an optional query, under the base
  URL. It is joined as text.
- A scheme, a `//`, a backslash, or a `.` or `..` segment is refused. Thus a
  value that an app puts into a path cannot carry the client's keys to
  another host. For another host, use `derive(base_url=...)`.
- A host with a character that the two IDNA standards treat differently
  (the sharp s, the final sigma, zero-width joiners) is refused. Pass the
  `xn--` form. The standard library knows only the older standard, and a
  silent difference from what a browser reaches is not acceptable.

### Streams

`stream` returns as soon as the headers arrive. `iter_bytes`, `iter_lines`,
`iter_events` and `body` read the rest. Leaving the block ends the exchange:
on HTTP/2 the stream is reset and the connection stays; on HTTP/1.1 the
connection closes. Cancelling the task does the same.

`iter_events(max_event_bytes=1 MiB)` caps what one unfinished event holds.
Past it the response ends with `ProtocolError`. A limit below 1 raises
`ValueError`. The count is the event type's bytes, plus for each data line
its bytes, its line feed and 64 for the `str` it becomes, plus every byte of
the line being read. So many short lines cannot hold far more memory than
the limit. The cap is an argument of the call, not client policy: it bounds
one reader, as `max_response_bytes` bounds one whole body.

### Client: policy

| Argument | Default | Notes |
| --- | --- | --- |
| `base_url`, `headers`, `params` | none | Merged into every request. |
| `timeout` | 30 s | One whole exchange. `None` is allowed and has to be written. |
| `stall_timeout` | none | The longest gap between bytes, for long streams that must not stall. |
| `follow_redirects` | `False` | `True`, or a function `(next_request, history) -> bool`. |
| `max_redirects` | 10 | Redirects followed (httpx counts the same way, with a default of 20). Go stops after 10 requests, which is 9 redirects: ours is one more. |
| `cookies` | none | `True` for a jar in memory, or a `CookieJar`. Every loop shares the jar. |
| `max_response_bytes` | 10 MiB | For whole responses. Streams are not limited. |
| `middleware` | none | See below. |
| `transport` | a new `Transport()` | Pass one to share connections between clients. |
| `shared` | `None` | Several loops call it (section 7). `Transport` takes it too. |

`api.derive(base_url=..., headers=...)` returns a client with other policy
on the same transport.

Redirects, when on, follow these rules whatever the function says:

- When a redirect leaves the origin, the default headers and params are not
  sent. Of the headers of the call, `Authorization`, `Cookie` and
  `Proxy-Authorization` are dropped. Other headers follow: this is stated in
  the changelog as a rule an app must act on.
- A redirect from `https` to `http` is not followed.
- 301, 302 and 303 drop the body. 303 turns any method but HEAD into a GET.
  301 and 302 turn any method but GET and HEAD into a GET (Go's rule; RFC
  9110 sections 15.4.2 and 15.4.3 allow it only for POST), so a `PUT` body
  never follows a 302 to another origin. `QUERY` is safe and idempotent: on
  301 and 302 it keeps its method and a bytes body. 307 and 308 repeat the
  body only if it can be sent again.
- A hop's body is read up to 2 KiB (Go's maxBodySlurpSize). If it ends
  within that, it is the hop's `content` in `history`. If not, the HTTP/1.1
  connection closes or the HTTP/2 stream resets, and the hop's `content` is
  empty.
- A 3xx with an empty `Location`, or a scheme other than `http` or `https`,
  is not followed.

The jar never lets a response over `http` replace, remove or evict a cookie
set with `Secure`. The jar ships no public-suffix list (import memory is
budgeted): it refuses a single-label `Domain` unless it is the host. A
caller passes `CookieJar(public_suffix=check)`: a `Domain` that is a public
suffix is then ignored, or host-only when it is the request host (RFC 6265
section 5.3 step 5).

### Transport: connections

| Argument | Default | Notes |
| --- | --- | --- |
| `tls` | `tls_context()` | System trust store, TLS 1.2 floor, the client's ALPN list. A caller's `ssl.SSLContext` is used as given and never changed. A floor below TLS 1.2, or a context made for servers, is refused. A context that does not check certificates or host names works and warns. There is no "do not verify" flag. |
| `http2` | `True` | `False` forces HTTP/1.1. |
| `cleartext_http2` | `False` | `True`: `http://` origins use HTTP/2 with prior knowledge. |
| `connect_timeout` | 10 s | DNS, TCP and TLS together. |
| `idle_connection_timeout` | 90 s | Go's number. |
| `ping_after`, `ping_timeout` | 15 s, 15 s | HTTP/2: a connection with open streams that hears nothing gets a ping. No answer closes it. |
| `max_connections_per_host` | none | As in Go. Counted per loop. A request over the limit waits. |
| `max_idle_connections_per_host` | 100 | Idle HTTP/1.1 connections kept per origin per loop; a finished one over it closes. `None` keeps all, `0` keeps none. HTTP/2 is not affected. Go differs: `MaxIdleConnsPerHost` defaults to 2 per host, and its 100 is `MaxIdleConns`, a total across hosts. |
| `proxy` | environment | `HTTPS_PROXY`, `HTTP_PROXY`, `NO_PROXY`, read once. HTTP proxies with `CONNECT`, no SOCKS. |
| `max_header_bytes` | 64 KiB | A larger response head fails. |

### One contract, and middleware

```python
type Send = Callable[[Request], Awaitable[Response]]
type ClientMiddleware = Callable[[Send], Send]
```

`Request` is a plain value. `client.send(request)` is what every method ends
in. A transport is a `Send`. So is the result of a middleware.

A middleware runs on every hop of a redirect chain, after the client has
dropped the credentials of a hop that leaves the origin. Thus a middleware
that adds a credential checks `request.left_origin`. The second review found
a first form of the `bearer` example that sent the token to the other
origin. Auth, signing, rate limits, retries on a status and logging are
middleware. That is why the client has no `auth=` and no hooks.

### Errors, retries, tracing

Five errors: `TimeoutError` (the builtin), `ConnectError`, `ProtocolError`,
`ResponseTooLarge` and `StatusError`. All but `TimeoutError` derive from
`ClientError`, a `RuntimeError`, so existing `except RuntimeError` tests hold.

The transport retries once, silently, only where nothing can happen twice
(Go's rule, plus HTTP/2 streams the server did not process): a reused
connection that failed before any response byte, for an idempotent method or
a request with an `Idempotency-Key` or `X-Idempotency-Key` header; any
method when nothing was written. A stream body is never sent twice. It never
retries on a status code: whether a 429 is safe to repeat is the caller's
knowledge, and a five-line middleware. With `span=c.span` a request is a
`client.request` step. The query and the headers are not recorded: they
carry keys.

## 4. HTTP/2 and HTTP/1.1

The rule is Go's: HTTP/2 wherever it can be negotiated, HTTP/1.1 everywhere
else, with no setting.

- **`https://`**: TLS offers `h2`, then `http/1.1`. All five model vendors we
  probed pick `h2`.
- **`http://`**: HTTP/1.1, because nothing negotiates without TLS.
  `cleartext_http2=True` uses HTTP/2 directly, with no fallback.
- **HTTP/2: one connection, many requests,** per loop (section 7). There is
  no pool to size.
- **HTTP/1.1: a pool, one request per connection,** and no pipelining. A
  finished connection returns to the pool and closes after
  `idle_connection_timeout`, or at once when the origin already holds
  `max_idle_connections_per_host`.
- **TCP keepalive** is on for every client socket: probes after 30 s idle, as
  in Go's DefaultTransport dialer.
- **Memory has a bound.** Body bytes are acknowledged to the server only as
  the caller reads them. An unread stream holds at most its 1 MiB window.
  One connection holds at most 16 MiB unread.
- **The server and a reset.** The rule is Go's net/http: a client that
  leaves is a signal, not a cancel, on both protocols. A reset stream marks
  the exchange disconnected, as a lost HTTP/1.1 connection does.
  `c.disconnected` turns True and `c.alive()` ends its block. Writes go
  nowhere; a body read raises `ClientDisconnected`. The handler runs to its
  end, and its exchange is not reused before that.
  - **What counts against the stream limit.** Open streams, which nghttp2
    caps at the advertised 256, plus the handlers of reset streams that
    still run, which the connection caps at 64. A handler whose response
    completed does not count: the client sees its stream closed. So a
    client inside the 256 is never refused, and nothing is refused at all.
    A reset past 64 cancels the oldest reset handler, as 5.9 cancelled
    every one. Go queues instead; a cap needs no queue and no refusal, and
    bounds one connection at 256 + 64 handlers that a client can see go
    away. The reset budget (100, then 33 a second) still ends a flood with
    GOAWAY `ENHANCE_YOUR_CALM`.
  - **When the connection closes.** Its reset handlers still running are
    cancelled 5 s later, on the loop's `Connections` tick. A connection
    whose only work is reset handlers is not closed for idleness, so their
    work is not cut by the close. Handlers of streams that were never reset
    stay as in 5.9.
  - **The rule for handlers.** Check `c.disconnected` or use `c.alive()`.
    Writes to a client that left do nothing and never raise: `write()`,
    `drain()`, `respond()`, `end()` and `write_headers()`, on both
    protocols, in any task, until the request finishes (its handler
    returned and its response is complete; a write after that raises
    `StarioRuntime`, as in 5.9). This is Go's net/http, where
    `Write` returns an error most code ignores and `r.Context()` is the
    signal. HTTP/1.1 in 5.9 already worked so, so no 5.9 app sees a new
    exception from a write. `w.drain()` to a client that left yields to the
    event loop once, so a `write(); await drain()` loop that never checks
    cannot hold the event loop. A broadcaster that holds only `w` reads
    `w.disconnected` (the same signal as `c.disconnected`) and drops the
    writer. `w.closing` is not that signal: it is also True while the
    connection closes or the app drains. A handler that only works is never
    cut. A body read
    from a client that left still raises `ClientDisconnected`, and a
    handler that ends with it while its client is gone ends quietly.

## 5. `TestClient` on the same client

`TestClient` keeps its constructor, methods and response types. It is **a
client whose transport is the app.**

| Part | `Client` | `TestClient` |
| --- | --- | --- |
| Transport | TCP and TLS | An in-memory pair: the client protocol on one end, the app's `HttpProtocol` on the other |
| `follow_redirects` | `False` | `True`, `max_redirects=20` |
| Cookie jar | none | On |
| Protocol | HTTP/2 where possible | HTTP/1.1; `http2=True` runs the server's HTTP/2 path |

`TestClient` adapts `Client` for in-process app tests through a private
subclass:

- every cookie goes with every request and is stored by name; `cookies` is a
  plain dict that is read on every request, and a `Set-Cookie` with an empty
  value, `Max-Age<=0`, or a past `Expires` removes one;
- 301, 302 and 303 turn any method but HEAD into a GET, and a call may
  pass an absolute URL;
- a `host` header is sent as given, so host-routed endpoints can be tested;
- `raise_for_status()` includes the response text in the error message;
- `base_url` and `max_redirects` are read on every request.

In 6.0, the 5.x `TestClient` compatibility shims (`stario.testing.wire`,
`request`, `cookies`, `encode`, `types`, and `_events59`) were removed:
`timeout=None` disables the timeout on both `Client` and `TestClient`,
decoded responses expose `response.decoded_from` with `Content-Encoding` and
`Content-Length` stripped, leaving `stream()` waits up to
`DEFAULT_GRACEFUL_SHUTDOWN_TIMEOUT` (5 s, cut to the request's deadline),
and both `TestResponse.iter_events()` and `TestStreamResponse.iter_events()`
follow WHATWG SSE rules directly (no `rules=` parameter).

The stricter rules of section 3 are for `Client`.

A fake outside service is a Stario app: `Client(base_url=...,
transport=AppTransport(fake_vendor))`. It replaces `httpx.MockTransport`
with handlers, which Stario users already know how to write.

## 6. How it fits the core

- **One clock per loop.** The client's deadlines are fields on the same
  `Connections` tick the server uses, and `VirtualTimeLoop` tests of client
  timeouts do not wait. The tick runs once a second, so a deadline that
  falls before the next tick gets one `loop.call_at` timer of its own: the
  tick arms it in a deadline's last second (and a wait arms it for a
  `stall_timeout` shorter than the tick). Every client deadline fires on
  time; a request with the default 30 s timeout that ends in time never
  holds a `TimerHandle`.
- **One loop per thread.** A `Client` is built once in bootstrap and shared
  by every worker loop (section 7).
- **Cython.** The extension `stario_cython.client` holds a client protocol
  on the `Ticked` base, llhttp in response mode, an nghttp2 client
  session, and the `iter_events` reader. `Connections` and `Ticked` live in
  `stario_cython.exchange`, so `Client` loads `exchange` and `codecs` but
  never loads `stario_cython.protocol` or the server's Python modules. A
  server that never calls out does not load `client`.
- **Shared, not copied,** and **Datastar stays out:** `iter_events` reads
  server-sent events as HTTP defines them.

## 7. Free threading

With `STARIO_THREADS=N` on a free-threaded build, N event loops run in N
threads and bootstrap runs once. So one `Client` is built on thread 0 and
called from handlers on every loop at the same time. The rules follow
`docs/free-threading.md`: affinity is the invariant, and nothing loop-owned
is ever shared.

### The model

**A `Client` is one object. Its connections belong to event loops: every
running loop that calls it gets its own.**

| How many | Of what | Per what |
| --- | --- | --- |
| One | `Client`: settings, default headers, middleware, the cookie jar | Per outside service, for the process |
| One set | Connections, so HTTP/2 multiplexing and the connection limit | Per event loop that has called the client |
| One | Request, response, stream | Per call. It stays on the loop that made it. |

The unit is the event loop, not the thread. With the default
`STARIO_THREADS=1` there is one loop: one client, one HTTP/2 connection per
host.

The client makes strange cases impossible or loud: connections are not
objects a developer can hold, a stream read from another loop raises, and
settings cannot change after opening. `repr(client)` says how many loops and
connections it has.

### How a request finds its connections

The state of a loop is stored **on the loop object itself**, one attribute
per transport. A request reads the attribute of the running loop. There is
no thread-local, no lock and no shared dictionary on the request path. The
state lives and dies with its loop, so a thread that runs a second loop finds
no attribute on it. asyncio and uvloop loops accept attributes. A loop type
that refuses them falls back to a dictionary keyed by loop.

This was chosen by measurement (Python 3.14, Apple M-series, pure-Python
stand-ins). Added to a method call, with 8 threads on 3.14t: the attribute on
the loop 31 ns, a shared dictionary keyed by loop 45 ns, `threading.local`
558 ns, a dictionary under a lock 1552 ns. `threading.local` does not scale
on 3.14.0t even when the object is immortal.

### Two rules that matter more than the lookup

Without the GIL, which shared objects a call touches costs more than how the
state is found. With 8 threads, a call on a normal shared object costs 1375
ns, and 46 ns when the object is immortal. `asyncio.get_running_loop()`
reached through the module name costs 1185 ns, and 68 ns as a direct
reference. Every thread that calls a shared object writes its reference
count, and all of them write the same cache line. So:

1. **A `Client`, its `Transport` and what they hold are made immortal as
   they are constructed,** on a free-threaded build whose server runs more
   than one loop. It must happen inside the constructor: CPython lets an
   object become immortal only while nothing else references it, and
   `stario_immortalize` checks that. They are never freed, which is right for
   an object opened in bootstrap. With one loop, with the GIL, and in tests,
   nothing is made immortal.
2. **The request path reaches nothing through a module name.** In Cython that
   means C calls and module-level references that are immortal.

The mechanism (`vendor/stario_immortal.h`; the helpers live in
`stario_cython.exchange`):

- **When a client is shared.** `shared=None` means: opened in the task that
  runs the server's bootstrap, with `STARIO_THREADS>1` (`stario.http.sharing`
  marks that task). A client that bootstrap opens inside `asyncio.gather` or
  `create_task` stays mortal: it works, but the loops contend for its
  reference counts. Open it in bootstrap's own code, or pass `shared=True`.
  A client made later, by `derive()` in a handler, stays mortal: an immortal
  client per request would never be freed.
- **The constructor.** The metaclass `Shared` (Cython) runs the whole
  construction and makes the object immortal while it holds the only
  reference. A shared client's transport and cookie jar are shared too. Every
  setting is stored as an immortal copy (`freeze`).
- **Policy is fixed once open.** Setting or deleting an attribute raises. A
  shared client freezes its middleware tuple and applies safe `freeze()` to
  the composed chain, only for the layer below and small values of exact
  builtin types. Shared closures and state that a middleware rebinds stay
  untouched and free to go.
- **A response on another loop.** Every read path, every close and the exit
  of a `stream()` block run the body's `check_loop()` first, so
  a private `ClientError` subclass (a programming bug, so not one of the five public errors) raises before anything changes. A body without it is
  never read (fail closed) but is still closed. A finished response is plain
  data.
- **The check.** `benchmarks/client/hotpath.py` lists every load on the
  request path that writes the reference count of a shared object. The count
  is none in Stario's code. The gated test module runs it.

### Who owns what

| State | Owner | Access |
| --- | --- | --- |
| Policy: base URL, default headers, timeouts, redirect rule, middleware | The `Client`, frozen when it opens | Read from any thread, no lock. `derive()` makes a new client. |
| Transport, proxy and TLS settings | The `Transport`, frozen when it opens | Read from any thread, no lock. The TLS context is built once and never changed. |
| Connections, parser or nghttp2 session, pool, connection limit | **Each worker loop** | Only that loop's thread touches them. |
| Deadlines | That loop's `Connections` tick | One clock per loop. |
| A `Request`, a `Response` being read | The task that made it | A finished `Response` may cross threads. A stream may not. |
| Cookie jar | The `Client`, shared by all loops | The only shared state that changes. Readers take the current snapshot with no lock. A response that sets a cookie builds a new snapshot and swaps it in under a `threading.Lock`, held for the swap only, never across an `await`. |
| Closed flag | The `Client` | Set once. A request after it raises. |

### Closing

Connections close only on the loop that owns them. Bootstrap teardown runs on
thread 0 after the workers stop. So there are two closers, both safe to run
twice:

- **The owning loop, at drain.** Client connections are registered with the
  loop's `Connections` registry beside the server's. A draining worker closes
  idle client connections at once and busy ones when their handlers finish.
- **`Client` exit.** It sets the closed flag, closes what the current loop
  owns, and asks other running loops to close their share with
  `call_soon_threadsafe`. It waits with a deadline and holds no lock while
  waiting. A loop opens its state under the lock that the close takes to list
  the states. A client closes a transport only when it made it.

### Cython rules for the new extension

The same ones the server follows, checked before the module is marked
`freethreading_compatible`:

- No process-global free lists. Pooled client exchanges, parser structs and
  buffers are per thread (`_Thread_local`, or one spare on the connection).
- One-time setup (the llhttp settings for response mode) runs once, at
  import, and is immutable afterwards. (A first build behind a check of the
  pointer, under a lock, raced: the thread sanitizer saw it.)
- Decoders come from the codec pools, which are already per thread.
- The extension imports nothing that turns the GIL back on.
- Shared objects on the request path are immortal, and the path reaches
  nothing through a module name (the two rules above).

### Proof

`TestClient` and the in-memory transport stay single-loop, and the suite does
not need a free-threaded build. A gated module (skipped unless the GIL is
off) runs: N loops sharing one `Client` against a loopback server over
HTTP/1.1 and HTTP/2; a shared cookie jar written from every loop; close from
thread 0 while other loops are mid-request; per-thread pool recycling; a run
under the thread sanitizer; and a scaling check (`benchmarks/client/scaling.py`):
N loops calling through one client must do close to N times the work of one.

On 3.14.0t, one `ssl.SSLContext` shared by 8 threads completed 3,200
parallel handshakes with no error, and the GIL stayed off. So the transport
builds one context.

## 8. Memory budget

A bare interpreter is 21 MB, `import asyncio` brings it to 27 MB. Every
Stario package imports none of its submodules when it loads (`stario`,
`stario.http`, `stario.http.client`, `stario.markup`, `stario.datastar`,
`stario.telemetry`, `stario.testing`, `stario.forms`). A name loads on first
use through a module `__getattr__` (`stario._lazy`) and is cached in the
package. Type checkers read the names from an `if TYPE_CHECKING:` block.

The module graph has no cycle (a test checks it), the version is read without
`importlib.metadata`, and `exchange` and `protocol` bind the server's names
when an `App` is made.

Resident memory (RSS) and modules of a fresh process, Apple M1, `.pyc` files
written. `tests/test_import_memory.py` measures the same over `import
asyncio`:

| Entry point | 3.14 | 3.14t |
| --- | ---: | ---: |
| Bare interpreter | 21.0 MB, 86 | 24.1 MB |
| `import asyncio` | 27.0 MB, 157 | 30.4 MB |
| `import stario` | 22.1 MB, 89 | 24.9 MB |
| `import stario`, an `App` and a route | 30.5 MB, 197 | 34.6 MB |
| `from stario import Client` | 31.1 MB, 210 | 35.2 MB |
| `from stario.testing import TestClient` | 32.6 MB, 240 | 37.9 MB |
| An app with a running server, one request | 31.6 MB, 208 | 36.5 MB |

### The budgets

Each budget has a test that runs in a fresh process. The module sets are
checked strictly everywhere. The memory ceilings are tight only where they
were measured (platform, machine, implementation, full Python version and
build): the measured numbers plus 0.25 MB traced and 0.8 MB RSS. Elsewhere
they are wide and catch only a whole server or client being loaded.

1. **`import stario` loads nothing else:** not `asyncio`, `pathlib`,
   `importlib.metadata` or `sysconfig`. It adds 0.75 MB over `asyncio`. What
   a server imports loads no client module: 4.8 MB RSS and 3.1 MB traced over
   `asyncio` (3.14t: 6.2 and 4.7).
2. **The client alone loads no server module** (including
   `stario_cython.protocol`), nor `pathlib`, `hashlib`,
   `importlib.metadata` or `sysconfig`. In 6.0 `Connections` and `Ticked`
   live in `stario_cython.exchange`, so `Client` loads only three extensions
   (`client`, `exchange`, `codecs`). In the 5.10 baseline (before `protocol`
   was split out) it cost 4.2 MB RSS and 2.6 MB traced over `asyncio`
   (3.14t: 5.0 and 3.2), with budgets of 5 MB RSS and 2.9 MB traced
   (3.14t: 5.8 and 3.45). A first request imports nothing: the client loads
   the executor module and the `idna` codec that asyncio's first host lookup
   would import.
3. **A connection and a stream have a measured cost** (RSS, 16 KiB pages;
   `tests/client/test_memory.py`):
   - an idle HTTP/1.1 connection: 2 to 8 KB in cleartext, about 324 KB over
     TLS on asyncio's loop;
   - an idle HTTP/2 connection: 23 to 30 KB in cleartext, about 349 KB over
     TLS;
   - an open HTTP/2 stream: 2 to 5 KB;
   - a compressed stream also holds its decoder (zstd: about 100 KB).

   With N loops an origin can hold N connections, so multiply by the loops
   that call out.

### Where an idle connection's memory goes

80% of an idle TLS connection is asyncio's TLS layer: `SSLProtocol` reads
into `bytearray(256 * 1024)`, which writes zeros over all of it. So every
connection keeps 256 KiB resident on asyncio's loops. uvloop does not write
its buffer. A lean replacement existed and was removed: it used private
attributes of asyncio's TLS layer, and decision 6 says CPython's TLS layer is
used as it is. The rest is OpenSSL's state and, on HTTP/2, the nghttp2
session (about 20 KB). A server that terminates TLS itself pays the same
256 KiB per connection. Apps behind a proxy that terminates TLS do not.

## 9. The benchmark

`httpx` (with `http2=True` and its `h2` extra) is the bar, run beside
Stario's client by the harness in `benchmarks/client/`
(`benchmarks/client/README.md` says how to run and read it). The gate: on
speed, beat `httpx` on every line and be level with `aiohttp` over HTTP/1.1.
On memory, use no more than `httpx`.

The result (Apple M1, TLS, median of 5 rounds):

- **Speed: met on every line.** Requests beat `httpx` by 10 to 61 times, and
  HTTP/1.1 beats `aiohttp` by 1.19 to 1.48 times.
- **Server-sent events: met.** 2.16 M events/s over HTTP/1.1 and 1.93 M over
  HTTP/2, against 1.01 M for `httpx` and 411 k for `aiohttp`. Every lane
  parses each event to (event, data, id). `iter_events` is in C
  (`EventReader`): the Python reader searched the whole buffer once per event.
- **Memory: met for import** (3.1 MB against 5.7 for `httpx`). **Not met for
  an open HTTP/1.1 stream over TLS:** 319 KB against 58 KB. The cause is
  asyncio's TLS layer, not the client's objects (section 8). Meeting the line
  needs a TLS layer of the client's own on `ssl.SSLObject`: decision 6
  refuses it. An open HTTP/2 stream reads 9 KB against 7.

## 10. Left out, and what sits on top

Left out: HTTP/3, WebSockets, SOCKS proxies, a sync API, response caching,
cookie persistence to disk, and a public-suffix list for the cookie jar. Each
can be added without changing the surface above.

Calls to model vendors are a separate package built on this client. Stario
holds no vendor rules, as it holds no Datastar rules outside
`stario.datastar`. The `stario-outside-api` skill in `stario-create` would
move from `httpx` to this client and to fake apps in tests.

## 11. Decisions

Made by Adam, 8 December 2026:

- `Client` sits beside `App`.
- HTTP/2 wherever it can be negotiated; `http://` stays on HTTP/1.1, as in
  Go. HTTP/1.1 uses a pool with one request per connection.
- TLS is always obeyed.
- The interface follows httpx; the structure and the parameters follow Go.
- Redirect following and a cookie jar are options. The jar is shared by all
  loops, and one request can carry its own cookies.
- Proxies come from the environment by default, as in Go.
- Async only.
- `httpx` is the benchmark.
- The client is safe under free threading, to the same standard as the
  server.
- The client and the `TestClient` change ship in the next 5.x minor.
- The aim is a small, thin library that is secure and fast by default.

Made for 5.10.0 on Adam's behalf, 9 December 2026, for long-term security
and maintenance. The minor rule holds: an app upgrades without edits. A
change an app could depend on keeps its 5.9 meaning in 5.x and warns at the
caller's line with the 6.0 spelling; it goes only in 6.0. The client is
new, so it has nothing to keep.

1. **`stario.testing.wire` and `stario.testing.request` are deprecated.**
   `TestClient` does not use them. Importing either, or reading any name
   from it, warns with the replacement (`TestClient`, `Client` with
   `AppTransport`, `Client.build_request`), and both go
   in 6.0. Their code moved to `_wire` and `_request`; the public modules
   are shims. No app in Mono imports them. `TestClient` used the normal
   way does not warn. `stario.testing.cookies`, `encode` and `types` are
   deprecated the same way: each name warns with what to write instead
   (the list is in the changelog), and the imports fail in 6.0.
2. **The caller rules are final, with no compatibility path.** A client
   with `base_url` takes paths only: a scheme, `//`, a backslash or a dot
   segment raises. Default headers and credentials do not follow a
   redirect to another origin. An `https` to `http` redirect is not
   followed.
3. **An HTTP/2 `RST_STREAM` is a signal to the handler, not a cancel.**
   5.9 cancelled the handler of a reset stream. 5.10 follows Go: the
   handler sees `c.disconnected` and runs to its end. A connection keeps at
   most 64 such handlers (the oldest is cancelled past that). Its writes go
   nowhere and never raise, in any task; `w.disconnected` is the signal
   (section 4). The rapid-reset budget stays as it is.
4. **`iter_events`.** The client's `Response.iter_events` follows WHATWG
   exactly, with `max_event_bytes`. `TestStreamResponse.iter_events`
   shipped in 5.9 with the old rules, so in 5.x it keeps the 5.9 output.
   The WHATWG reader runs on the same bytes as the source of truth, and a
   linear rewrite of the 5.9 reader (`stario.testing._events59`) builds
   the 5.9 output. Each 5.9 event is matched with the next WHATWG event,
   keys and their order included; at the first mismatch, or WHATWG
   events left at the end, the stream warns once and the comparison
   stops. `iter_events(rules="whatwg")` reads by the 6.0 rules now, with
   no warning. An event over `max_event_bytes` warns there (6.0 raises
   `ProtocolError`). An unfinished event over 64 MiB raises even under
   the 5.9 rules: 5.9 had no bound, and a bound is a security fix. The 5.9
   split took the first `\r\n\r\n` anywhere in the buffer before any
   `\n\n`; the rewrite takes whichever comes first, which differs only
   for a stream that mixes the two line endings.
5. **Other behaviour a 5.9 app could see was checked against 5.9.0** (the
   same scenarios run on the PyPI wheel and on this branch, outputs
   diffed). Kept: `TestResponse` as the 5.9 dataclass (fields, `==`,
   `repr`, `replace`, `asdict`), assigning `client.cookies`, the query form, the
   `raise_for_status()` message, the too-many-redirects message, the 5.9
   reading of `Set-Cookie` in `TestClient`, and the submodules as
   attributes of `stario.testing`. Not kept, because 5.9 ended in an
   error there: a compressed stream is decoded, an unknown charset reads
   as UTF-8, and an empty `Location` is not followed. The errors are
   `RuntimeError` subclasses now (`StatusError`, `ClientError`), so an
   `except RuntimeError` still catches them. The lazy imports and
   `stario.json` reading the GIL state change nothing an app sees.
6. **No TLS layer of the client's own.** asyncio's TLS stays. An open
   HTTP/1.1 stream over TLS costs 319 KB on asyncio's loop against 58 KB
   for `httpx` (section 8), and that gap is accepted: a TLS layer of our own on
   `ssl.SSLObject` adds security surface that CPython maintains for us
   today. Revisit it only if a real app needs many parallel HTTP/1.1 TLS
   streams.
7. **`Content-Encoding: deflate` accepts raw deflate too.** RFC 9110 says
   zlib, but some servers send raw deflate, and browsers and `httpx`
   accept both. The first two bytes decide: a valid zlib header (method
   8, a window of at most 32 KiB, a multiple of 31) is zlib, anything else
   raw deflate. Nothing is decoded before those two bytes, so the outcome
   does not depend on how the body was split, and the decompression
   limits are the same for both.
8. **No guard against private addresses in 5.10.** An app that fetches
   URLs its users give must check the host itself. A guard (refusing
   loopback, private, link-local and metadata addresses after DNS, on
   every redirect hop) is a candidate for a later minor, as an opt-in
   `Transport` option. The jar has no public-suffix list either.

Git history keeps the order of work and the proof.

## 12. Wire rules

The rules below were written before the tests and are kept for a maintainer.
"Refuse" means raising before anything is sent. "Fail" means `ProtocolError`
and a closed connection.

### Requests

- A URL is `http` or `https` with a host. Port 0 and a host with an invisible
  character are refused. So are a method, header name, header value or
  multipart name with a CR, an LF or a control character.
- `Host` and `:authority` come from the URL. A caller cannot set
  `Content-Length` or `Transfer-Encoding`, except that a streamed body (an
  async iterable) may declare its length with one `content-length` of plain
  digits. The body then goes with that length and no chunked framing, and a
  stream that yields fewer or more bytes fails (`ProtocolError`, connection
  closed or stream reset) before any byte past the length is sent. `Accept-Encoding` is added unless
  set, and `User-Agent` is `stario/<version>` unless set.

### Responses

- Both `Content-Length` and `Transfer-Encoding`, two different
  `Content-Length` values, and a malformed chunk size fail. These are the
  request-smuggling shapes.
- A head larger than `max_header_bytes` fails (the status line counts). More
  than 10 interim (1xx) responses fail. Chunk extensions over 16 KiB on one
  line fail.
- A status below 100, a version other than HTTP/1.0 or HTTP/1.1, and a
  `Transfer-Encoding` other than one `chunked` fail.
- `HEAD`, 204 and 304 have no body, whatever the headers say. A 1xx has no
  body and is skipped, except 101, which fails.
- A body shorter than its `Content-Length`, or a connection closed
  mid-chunk, fails. A body with no framing is whole only after a verified
  close (TLS `close_notify`, or a clean TCP close).
- Decoding covers zstd, Brotli, gzip and deflate; the response then has no
  `Content-Encoding` and no `Content-Length` (as Go), and `decoded_from` names
  the encoding. An unknown `Content-Encoding` is returned as it is. Trailers are read and dropped.

### HTTP/2

- A pushed stream is reset.
- The receive windows are raised from the 64 KiB default so a large body is
  not throttled. A stream nobody reads stops the server at its window.
- `GOAWAY`: streams above the last id are retried on a new connection, the
  rest finish. `REFUSED_STREAM` is retried once. Another reset fails that
  request only.
- When the server's stream limit is reached, a second connection opens.
- Cancelling a request resets its stream and keeps the connection.
- `CONTINUATION` floods and header blocks are bounded by `max_header_bytes`
  and nghttp2's own limits.
