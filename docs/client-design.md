# An HTTP client in Stario

Status: built, December 2026 (stages 1 to 6 of `docs/client-plan.md`; stage 7,
the release, is open). This note states the client's public surface and the
change to `TestClient`, and keeps the reasons. Section 11 lists what is
decided. The user documentation is on stario.dev (how-tos/outside-apis and
reference/client).

## 1. The idea

Stario speaks HTTP in one direction today. This design makes it speak both:
one HTTP core, a server and a client, sharing headers, cookies, JSON, the
compression codecs, TLS setup, the clock and tracing.

Three things make this worth doing:

- **Stario already contains half a client.** `stario.testing` serializes
  requests to HTTP/1.1 bytes, parses the responses with its own reader,
  encodes forms and multipart bodies, keeps a cookie jar and follows
  redirects: about 2,100 lines. It exists only for tests and speaks HTTP/1.1
  only, so no app test reaches the server's HTTP/2 path.
- **The C libraries are already loaded.** llhttp parses responses as well as
  requests, and nghttp2 has a client session next to the server session. Every
  Stario app has both in memory.
- **Outside calls cost more than they should.** Measured on one machine
  (peak memory at import, on top of Stario): `httpx` +5 MB, `niquests`
  +14 MB, the `anthropic` SDK +68 MB, `pydantic_ai` +37 MB. Three deployed
  apps import an HTTP client today.

The client should feel like any other: someone who knows `httpx` reads the
code without help. Underneath, each default is a decision with a reason, and
the structure comes from Go's `net/http`, which has the cleanest split of any
client we looked at.

## 2. What we take from Go and from httpx

Checked against `go doc net/http` (Go 1.25) and `httpx` 0.28.1.

| Source | What it does | What we do |
| --- | --- | --- |
| Go | `Client` is policy (redirects, cookie jar, timeout). `Transport` is connections (TLS, protocols, proxy, limits). | The same two objects, with the same split. |
| Go | `RoundTripper`: one method, request in, response out. It must not interpret the response, follow redirects, or touch cookies, and an error means "no response". | The same contract, as a function type. Client middleware wraps it, as server middleware wraps a handler. |
| Go | `Client.Timeout` covers the connect, every redirect and reading the body. Zero means no timeout, which is the best-known mistake in Go clients. | One `timeout` with that meaning. The default is 30 s, never "none". |
| Go | The caller must close and drain `Response.Body`, or the connection is not reused. | A response is whole by default. A stream is a context manager, so it cannot leak. |
| Go | Redirects: followed, at most 10. `Authorization` and `Cookie` are dropped when the redirect leaves the domain. `CheckRedirect` is a function. | Off by default (as httpx). When on: at most 10, the same header rule, and a function can decide. |
| Go | `Jar == nil` means no cookies. | The same: no jar unless one is given. |
| Go | A request is retried only on a connection that worked before, when it is idempotent (GET, HEAD, OPTIONS, TRACE, or it carries `Idempotency-Key`) and its body can be sent again. | The same rule, plus HTTP/2 streams the server says it did not process. |
| Go | Proxies come from `HTTPS_PROXY`, `HTTP_PROXY`, `NO_PROXY` by default. httpx does the same (`trust_env=True`). | The same, with `trust_env=False` to turn it off. |
| Go | HTTP/2 over TLS by default. An HTTP/2 connection can die silently unless pings are configured, and they are off by default. | HTTP/2 over TLS by default, and pings on by default. |
| Go | Compression is transparent, unless the caller set `Accept-Encoding`; then the caller gets the raw bytes. | A body with a known `Content-Encoding` (zstd, Brotli, gzip) is always decoded, as httpx does: `TestClient` already promised that. The transport adds `Accept-Encoding` unless the caller set it. |
| Go | `httptrace` reports DNS, connect, TLS, connection reuse and first byte. | The same moments, as events on the request's span. |
| httpx | Method names and arguments: `get`, `post`, `stream`, `params`, `json`, `data`, `files`, `content`, `headers`, `cookies`, `base_url`, `follow_redirects`. | The same names. `TestClient` already uses them. |
| httpx | `Timeout(5.0)` applies to each connect, read and write, not to the whole call. A slow drip never times out. | A total `timeout`, and a separate `idle_timeout` for gaps. |
| httpx | `http2=False` unless an extra is installed. | HTTP/2 is the default and needs nothing installed. |
| httpx | Sync and async clients, more than 20 exception classes, `Limits`, `mounts`, `event_hooks`, `auth` flows. | Async only, 5 errors, one limit, middleware in place of hooks and auth. |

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

- **The word is "client".** It is not a connection (it holds several, and
  opens them only when a request needs one) and not a session (it keeps no
  state unless a cookie jar is given). Go and httpx use the same word.
- **`Client` sits beside `App`** in the root import. It is exported lazily, so
  `import stario` does not load it (section 8).
- **One per outside service,** opened in bootstrap and passed to the objects
  that use it, like a database. Never module state, and no global default
  client.
- **Async only.** Stario runs on an event loop, and so does everything that
  calls this. A script uses `asyncio.run`. A second, sync API would double the
  surface for no user we have.

### Requests

```python
response = await api.get("/books", params={"q": q}, span=c.span)
response = await api.post("/books", json={"title": title}, timeout=10.0)

response.status_code, response.headers, response.content, response.text
response.json(), response.ok, response.raise_for_status()
response.http_version, response.elapsed, response.url, response.history
```

`cookies=` on one call sends those cookies with that request only: they are
added to what the jar would send, and they are not stored. A `cookie` header
that the caller sets is sent too, with the others appended to it.

### What a call may address

A client with a `base_url` talks to that origin and to nothing else:

- The argument of a call is a path, with an optional query, under the base
  URL. It is joined as text. The result always has the scheme, host and port
  of the base, and its path starts with the base path.
- An argument with a scheme, a `//`, a backslash, or a `.` or `..` segment is
  refused. So a value that an app puts into a path cannot move the request to
  another host, where it would carry the client's keys. For another host, use
  `derive(base_url=...)` or another client.
- A client with no `base_url` takes absolute `http` or `https` URLs.
- A query that the caller wrote is sent byte for byte. `params` are encoded
  and appended to it.
- A host name with a character that the two IDNA standards treat differently
  (ß, ς, and the zero-width joiners) is refused; pass the `xn--` form. The
  standard library only knows the older standard, and a silent difference
  from what a browser would reach is not acceptable.

`request`, `get`, `query`, `head`, `post`, `put`, `patch`, `delete` and
`options` take `params`, `headers`, `cookies`, `json`, `data`, `files`,
`content`, `follow_redirects`, `timeout` and `span`. `content` also accepts an
async iterator of bytes, for an upload that is not in memory.

### Streams

```python
async with api.stream(
    "POST", "/v1/messages", json=payload, idle_timeout=30.0
) as response:
    async for event in response.iter_events():  # server-sent events
        ...
```

`stream` returns as soon as the headers arrive. `iter_bytes`, `iter_lines`,
`iter_events` and `body` read the rest.

`iter_events` reads the stream by the WHATWG event-stream rules (HTML,
"Server-sent events"): CRLF, LF or CR ends a line, a blank line dispatches,
one leading BOM is dropped, one space after the colon is dropped, an event
with no data is not dispatched, an `id` with a NUL is ignored, and the last
event ID carries over. Each event is a dict: `data` always, `event` when the
server set a type, `id` when the last event ID is not empty; `retry` is not
exposed. `iter_events(max_event_bytes=1 MiB)` caps what one unfinished
event holds; past it the response ends with `ProtocolError`, and a limit
below 1 raises `ValueError`. The count is: the event type's bytes; for each
data line, its bytes, its line feed and 64 for the `str` it becomes (so
many short lines cannot hold far more memory than the limit: measured at
0.8 to 1.0 times it); and every byte of the line being read, its field name
and colon included. So an event's data can be at most the limit minus that
prefix (`data: `) and 65 bytes. The cap is an argument of the call, not
client policy: it bounds one reader, as `max_response_bytes` bounds one
whole body, and streams are otherwise not limited. Leaving the block ends the exchange:
on HTTP/2 the stream is reset and the connection stays; on HTTP/1.1 the
connection closes. Cancelling the task does the same.

### Client: policy

| Argument | Default | Notes |
| --- | --- | --- |
| `base_url`, `headers`, `params` | none | Merged into every request. |
| `timeout` | 30 s | One whole exchange: connect, redirects, body. `None` is allowed and has to be written. |
| `idle_timeout` | none | The longest gap between bytes. For streams that run long but must not stall. |
| `follow_redirects` | `False` | `True`, or a function `(next_request, history) -> bool`. |
| `max_redirects` | 10 | Go's number. |
| `cookies` | none | `True` for a jar in memory, or a `CookieJar`. The jar scopes cookies by domain, path, `Secure` and expiry, and every loop shares it. |
| `max_response_bytes` | 10 MiB | For whole responses. Streams are not limited. |
| `middleware` | none | See below. |
| `transport` | a new `Transport()` | Pass one to share connections between clients. |
| `shared` | `None` | Several event loops call it. `None`: when opened in the bootstrap of a server with `STARIO_THREADS>1`. On a free-threaded build it is then immortal (section 7). `Transport` takes it too. |

`api.derive(base_url=..., headers=...)` returns a client with other policy on
the same transport: one set of connections, several views of it.

Redirects, when on, follow these rules whatever the function says:

- When a redirect leaves the origin (another scheme, host or port), the
  client's default headers and params are not sent at all. Of the headers the
  caller passed on that call, `Authorization`, `Cookie` and
  `Proxy-Authorization` are dropped.
- A redirect from `https` to `http` is not followed.
- 303 becomes a GET; 301 and 302 turn a POST into a GET; 307 and 308 repeat
  the body only if it can be sent again.

The jar never lets a response over `http` replace or remove a cookie that was
set with `Secure`.

### Transport: connections

| Argument | Default | Notes |
| --- | --- | --- |
| `tls` | `tls_context()` | The system trust store, a TLS 1.2 floor, and the client's ALPN list. An `ssl.SSLContext` replaces it: it is used exactly as given and never changed, a floor below TLS 1.2 is refused, and one that does not check certificates or host names is allowed with a warning. `tls_context(cafile=...)` is the starting point for a private CA. There is no "do not verify" flag. |
| `http2` | `True` | `False` forces HTTP/1.1. See section 4. |
| `cleartext_http2` | `False` | `True`: `http://` origins use HTTP/2 with prior knowledge. |
| `connect_timeout` | 10 s | DNS, TCP and TLS together. |
| `idle_connection_timeout` | 90 s | An unused connection closes after this. Go's number. |
| `ping_after`, `ping_timeout` | 15 s, 15 s | HTTP/2: a connection with open streams that hears nothing gets a ping; no answer closes it. |
| `max_connections_per_host` | none | No limit, as in Go. When set, it is counted per worker loop (section 7), and a request over the limit waits for a free connection. HTTP/2 opens one connection, and another only when the server's stream limit is reached. |
| `proxy` | from the environment | `HTTPS_PROXY`, `HTTP_PROXY`, `NO_PROXY`. A URL sets it; `trust_env=False` ignores the environment. HTTP proxies with `CONNECT`; no SOCKS. |
| `max_header_bytes` | 64 KiB | A response head larger than this is refused. |

A response cannot hold a connection by being forgotten. The tick ends it
when its deadline passes. One that is dropped unread is closed by a finalizer,
with a `ResourceWarning`. One that is kept but never read is ended after
`idle_connection_timeout`. A response that someone has started to read is the
caller's to finish. Closing a transport aborts the requests still running on
it; they fail with a clear error.

The idle timeout is measured from the last byte that moved, never early and
at most one tick late. It does not run while a connection is being made or
while a request waits for a pool slot: `connect_timeout` and the exchange
timeout cover those.

### One contract, and middleware

```python
type Send = Callable[[Request], Awaitable[Response]]
type ClientMiddleware = Callable[[Send], Send]
```

`Request` is a plain value: method, URL, headers, content, timeouts, span.
`client.send(request)` is what every method above ends in. A transport is a
`Send`. So is a client middleware's result, exactly as a server middleware
turns a `Handler` into a `Handler`:

```python
def bearer(token: str) -> ClientMiddleware:
    def wrap(send: Send) -> Send:
        async def with_token(request: Request) -> Response:
            if not request.left_origin:
                request.headers.set("authorization", f"Bearer {token}")
            return await send(request)

        return with_token

    return wrap
```

A middleware runs on every hop of a redirect chain, after the client has
dropped the credentials of a hop that leaves the origin. So one that adds
a credential checks `request.left_origin` (True when a redirect took the
request to another scheme, host or port than the call started at), as
above. The second review found the first form of this example sending the
token to the other origin. `stario.http.client.bearer` is this middleware,
ready to use: it also takes a function for a token that is refreshed, and
keeps a caller's own `authorization`.

Auth, signing, rate limits, retries on a status and logging are all
middleware. That is why the client has no `auth=` and no hooks. A transport
follows Go's rule: it never interprets a response, and it raises only when
there is no response.

### Errors

| Error | When |
| --- | --- |
| `TimeoutError` | A deadline passed (the builtin, as `TestClient` raises today). |
| `ConnectError` | DNS, TCP, TLS or the proxy failed before a request was sent. |
| `ProtocolError` | The peer broke HTTP, or reset the stream. |
| `ResponseTooLarge` | The body passed `max_response_bytes`. |
| `StatusError` | `raise_for_status()` on a 4xx or 5xx; it carries the response. |

All but `TimeoutError` derive from `ClientError`. `raise_for_status` raises
`RuntimeError` today; `StatusError` would subclass it, so existing tests hold.

### Retries

The transport retries once, silently, and only where nothing can happen
twice:

- an HTTP/2 stream the server refused, or one above the last id in `GOAWAY`;
- a request on a reused connection that failed before any response byte,
  when the method is GET, HEAD, OPTIONS or TRACE, or the request carries an
  `Idempotency-Key` header, and the body can be sent again.

It never retries on a status code. Whether a 429 or a 503 is safe to repeat
is the caller's knowledge, and it is a five-line middleware.

### Tracing

Stario passes spans by hand and uses no context variables, so the client does
the same. With `span=c.span`, a request is a step named `client.request`
with the method, origin, path, status, protocol, bytes, and events for DNS,
connect, TLS, a reused connection and the first byte. Without it there is no
span and no cost. The query string and headers are not recorded: they carry
keys.

## 4. HTTP/2 and HTTP/1.1

The rule is Go's: HTTP/2 wherever it can be negotiated, HTTP/1.1 everywhere
else, with no setting.

- **`https://`**: TLS offers `h2`, then `http/1.1`, and the server picks. All
  five model vendors we probed pick `h2`.
- **`http://`**: HTTP/1.1, because there is no negotiation without TLS. Go,
  httpx and curl do the same. `Transport(cleartext_http2=True)` makes
  `http://` origins use HTTP/2 directly, for calls between apps that are
  known to speak it; there is no fallback in that mode.
- **HTTP/2: one connection, many requests.** Requests to one origin share one
  connection per worker loop (section 7). There is no pool to size and no
  handshake per parallel call.
- **HTTP/1.1: a pool, one request per connection.** A request takes an idle
  connection or opens a new one. Requests are never queued behind each other
  on one connection (no pipelining). A finished connection goes back to the
  pool and closes after `idle_connection_timeout`.
- **Dead connections are found.** Pings are on (section 3). A client that
  waits forever on a connection the network dropped is the known failure of
  HTTP/2 clients.
- **Server push is refused.** `SETTINGS_ENABLE_PUSH` is 0.
- **Memory has a bound.** Body bytes are acknowledged to the server, for the
  stream and for the connection, only as the caller reads them. So an unread
  stream holds at most its 1 MiB window, and one connection holds at most its
  16 MiB window unread, however many streams it carries. A stalled stream
  holds up the others only when the caller keeps more than 16 MiB unread on
  that connection.
- **A server that does not speak HTTP/2 is found.** Until the server's first
  `SETTINGS` frame arrives, the connection is still being made, so
  `connect_timeout` covers the wait. The first request is sent at once and
  does not wait a round trip.
- **Headers.** HTTP/2 forbids the connection-specific headers `connection`,
  `keep-alive`, `proxy-connection`, `upgrade`, and `te` with any value but
  `trailers`, so they are left out of the request. Thus `Connection: close`
  does not force a new connection over HTTP/2. `host`, `content-length` and
  `transfer-encoding` are refused, as over HTTP/1.1. `authorization` and
  `proxy-authorization` go out as never-indexed literals, so they never enter
  the header compression table.
- **The server and a reset.** When a client resets a stream, Stario's server
  cancels the handler at once. When an HTTP/1.1 connection drops, the handler
  only sees `c.disconnected`. The cancel protects the server against the
  rapid-reset attack: a reset stream no longer counts against the stream
  limit, so handlers that kept running after a reset could pile up without
  bound. A handler that uses `c.alive()` or `finally` behaves the same on both
  protocols. A handler that polls `c.disconnected` loses the code after its
  loop on a reset.

## 5. `TestClient` on the same client

`TestClient` keeps its constructor, its methods and its response types. With
the split of section 3 it becomes very little: **a client whose transport is
the app.**

| Part | `Client` | `TestClient` |
| --- | --- | --- |
| Transport | TCP and TLS | An in-memory pair: the client protocol on one end, the app's `HttpProtocol` on the other |
| `follow_redirects` | `False` | `True`, `max_redirects=20`, as today |
| Cookie jar | none | On, as today |
| Protocol | HTTP/2 where possible | HTTP/1.1 through 5.x; `http2=True` to run the server's HTTP/2 path |

What moves and what goes:

| Today in `stario.testing` | After |
| --- | --- |
| `request_bytes` writes HTTP/1.1 by hand | The client's request writer |
| `ResponseReader` parses status, headers, lengths and chunks in Python | The client's response parser (llhttp, nghttp2) |
| `prepare_request`, `encode.py`, `cookies.py`, the redirect loop | Move into the client |
| `MemoryTransport` holds one side | A pair |

`TestClient` keeps what a 5.9 test observes, through a private subclass of
the client: every cookie goes with every request and is stored by name (the
`cookies` attribute is a plain dict, read on every request, so a test may
replace it), 301, 302 and 303 turn any method into a GET, a call may pass an
absolute URL, the query is written as 5.9 wrote it, and a `host` header is
sent as given. `raise_for_status()` and too many redirects keep the 5.9
messages, and `Set-Cookie` is read with `http.cookies` as in 5.9. The
stricter rules of section 3 are for `Client`. The module paths under
`stario.testing` that 5.9 had still import; `wire` and `request` warn (see
section 11).

`TestStreamResponse.iter_events()` keeps the 5.9 rules through 5.x and
warns where 6.0 differs; `rules="whatwg"` reads by section 3's rules now.
The WHATWG reader runs beside the 5.9 one as the source of truth, and the
two outputs are compared event by event (section 11).

Everything a test can see that a real client cannot (the handler task, the
request span id, `disconnect`, `exchanges`, the test tracer) stays in
`stario.testing`, fed by the in-memory transport. `TestResponse` and
`TestStreamResponse` are the client's response types plus `span_id`.

The same transport is public for one more use: **a fake outside service is a
Stario app.**

```python
async with Client(
    base_url="https://api.vendor.com", transport=AppTransport(fake_vendor)
) as api:
    ...  # the code under test calls the vendor; the fake answers in memory
```

That replaces `httpx.MockTransport` in app tests with handlers, which is the
thing Stario users already know how to write.

The gate for this change: Stario's own tests and every app's tests pass
unchanged. Virtual time keeps working (section 6).

## 6. How it fits the core

- **One clock per loop.** The client's deadlines (connect, exchange, idle,
  ping, idle connection) are fields on the same `Connections` tick the server
  uses. No `TimerHandle` per request, and `VirtualTimeLoop` tests of client
  timeouts do not wait. (`docs/time-design.md`)
- **One loop per thread.** A `Client` is built once in bootstrap and shared
  by every worker loop. Section 7 says what that takes.
- **Cython.** A new extension, `stario_cython.client`: a client protocol on
  the existing `HttpConnection` base, llhttp in response mode, and an nghttp2
  client session with request submission and a data provider for request
  bodies (the callbacks are the ones the server already binds). It is its own
  extension so a server that never calls out does not load it. The client
  loads `exchange` (for `Headers` and `Ticked`) and `protocol` (for
  `Connections`), but not the server's Python modules: those two bind the
  handler, telemetry and redirect names when an `App` is made (section 8).
- **Shared, not copied.** `Headers`, cookie parsing, `stario.json`, the
  zstd, Brotli and gzip codecs, and the TLS rules.
- **Datastar stays out.** `iter_events` reads server-sent events as HTTP
  defines them. Reading Datastar events from them stays in `stario.datastar`
  and `stario.testing`.

## 7. Free threading

With `STARIO_THREADS=N` on a free-threaded build, N event loops run in N
threads and bootstrap runs once. So one `Client` is built on thread 0 and
then called from handlers on every loop, at the same time, with no GIL. The
rules below follow `docs/free-threading.md`: affinity is the invariant, and
nothing loop-owned is ever shared.

### The model

**A `Client` is one object. Its connections belong to event loops: every
running loop that calls it gets its own.**

That one sentence is the whole model, and it is the one a developer needs:

| How many | Of what | Per what |
| --- | --- | --- |
| One | `Client`: settings, default headers, middleware, the cookie jar if there is one | Per outside service, for the whole process |
| One set | Connections, and so HTTP/2 multiplexing and the connection limit | Per event loop that has called the client |
| One | Request, response, stream | Per call; it stays on the loop that made it |

The unit is the event loop, not the thread. A Stario worker has one loop per
thread, so there the two are the same. But a thread with no loop cannot await
anything, and a thread that runs one loop after another has had two.

With the default `STARIO_THREADS=1` there is one loop, so this reads as "one
client, one HTTP/2 connection per host". The table only starts to matter with
more worker loops.

Why not the two other shapes:

- **A client per loop, made by the developer.** Bootstrap runs once and the
  page objects it builds are shared by every loop, so each handler would have
  to look up "the client of my loop". That is this design with the lookup
  moved into every app.
- **One set of connections on one loop, with the other threads handing
  requests over.** Simple to picture, but every request pays two thread hops
  and all outside I/O runs on one core. It also breaks the server's rule that
  work never moves between loops.

The client makes the strange cases impossible or loud: connections are not
objects a developer can hold or pass around; a stream read from another loop
raises; settings cannot change after opening. `repr(client)` says how many
loops and connections it has, for logs.

### Calling from another thread

The client never picks a loop for the caller. There are three cases:

1. **A coroutine on any event loop** (a handler, `app.create_task`, a job
   scheduler with its own loop in its own thread): `await api.get(...)`. It
   uses that loop's connections, opening them on first use. Nothing to set up.
2. **Blocking code in a thread** (`asyncio.to_thread`, a writer thread): it
   has no loop, so it does not call the client. The rule is the one Stario
   already has for database writes: do the network call in the coroutine,
   before or after the thread part, and pass the data in or out. Threads
   compute; loops do I/O.
3. **Blocking code that must wait for a call**: hand it to a loop on purpose,
   with the standard tool, and wait: `asyncio.run_coroutine_threadsafe(api.get(url), loop).result()`.
   The request runs on that loop, on that loop's connections. The developer
   chose the loop; the client did not guess.

A loop that ends closes its own connections: the client hooks the loop's
shutdown, so `asyncio.run(job())` in a thread leaves no socket behind.

### How a request finds its connections

The state of a loop is stored **on the loop object itself**, one attribute
per transport. A request asks for the running loop and reads that attribute:

```python
class Transport:
    def __init__(self, ...):
        self._slot = f"_stario_client_{next(_ids)}"   # this transport's attribute on every loop
        self._states = {}                             # cold path: loop -> state, for close and repr
        self._states_lock = threading.Lock()

    def _state(self, _running=asyncio.get_running_loop) -> LoopState:
        loop = _running()                             # raises outside a coroutine
        try:
            return getattr(loop, self._slot)
        except AttributeError:
            return self._open_state(loop)             # first call on this loop: takes the lock once
```

There is no thread-local, no lock and no dictionary shared between threads on
the request path, and nothing to check: the state lives and dies with its
loop, so a thread that runs a second loop simply finds no attribute on it.
asyncio loops and uvloop loops both accept attributes (checked on uvloop
0.23). A loop type that refuses them falls back to the dictionary, which is
the third-fastest row below.

This was chosen by measurement (`benchmarks/client/lookup.py`; Python 3.14
on an Apple M-series machine; pure-Python stand-ins, so the order matters and
the absolute numbers do not). Nanoseconds added to a method call on the
client:

| Lookup | 3.14, one thread | 3.14t, one thread | 3.14t, 8 threads |
| --- | ---: | ---: | ---: |
| Attribute on the loop (chosen) | 13 | 14 | 31 |
| Dictionary on the loop, keyed by client | 26 | 21 | 39 |
| Shared dictionary keyed by loop | 29 | 23 | 45 |
| `threading.local` | 34 | 39 | 558 |
| `threading.local`, checked against the running loop | 57 | 60 | 618 |
| Shared dictionary under a lock | 102 | 100 | 1552 |

`threading.local` was this note's first choice and is the second-worst once
threads run in parallel: on 3.14.0t it does not scale even when the object is
immortal.

### Two rules that matter more than the lookup

The same benchmark shows that, without the GIL, which shared objects a call
touches costs far more than how the state is found:

| A call from 8 threads at once | ns |
| --- | ---: |
| A method call on a normal shared object | 1375 |
| The same call when the object is immortal | 46 |
| `asyncio.get_running_loop()` reached through the module name | 1185 |
| The same function held as a direct reference | 68 |

Every thread that calls a shared object writes its reference count, and all
of them write the same cache line. `docs/free-threading.md` found the same for
markup and fixed it with `stario_immortalize`. For the client:

1. **A `Client`, its `Transport` and what they hold are made immortal as
   they are constructed**, on a free-threaded build whose server runs more
   than one loop. It has to happen inside the constructor: CPython only lets
   an object that nothing else references yet become immortal, and
   `stario_immortalize` checks that. They are never freed afterwards, which
   is right for an object opened in bootstrap. With one loop, with the GIL,
   and in tests, nothing is made immortal.
2. **The request path reaches nothing through a module name.** In Cython
   that means C calls and module-level references that are immortal, as the
   markup caches are.

Without rule 1, every outside call costs about 1.4 µs more with 8 loops than
with one, and the cost grows with the number of loops.

How stage 4 built the two rules (`vendor/stario_immortal.h`; the
helpers are process-wide and live in `stario_cython.exchange`, which the
server loads too):

- **When a client is shared.** `Client(..., shared=None)` and
  `Transport(..., shared=None)`. `None` means: in the task that runs the
  server's bootstrap startup for `STARIO_THREADS>1`. The server marks that
  task in `stario.http.sharing` (a context variable that names the task)
  and removes the mark before any handler runs. Another thread, a task that
  bootstrap starts, and anything built later read no mark. So a client that
  bootstrap opens inside `asyncio.gather`, a `TaskGroup` or `create_task`
  stays mortal: it works and nothing leaks, but the loops contend for its
  refcounts. Open it in bootstrap's own code, or pass `shared=True`. `True`
  asks for it anywhere (loops in threads of your own), `False` never. A
  client made later, for example by `derive()` in a handler, stays mortal:
  an immortal client per request would never be freed.
- **The constructor.** `Client` and `Transport` stay Python classes. Their
  metaclass, `Shared` (Cython), runs the whole construction and makes the
  new object immortal while it still holds the only reference. A transport
  that a shared client makes is shared too, and so is its cookie jar
  (`new_shared`). Every setting is stored as an immortal copy (`freeze`: a
  str interned, a tuple, bytes, float or int copied). A client that is not
  shared keeps everything mortal, its transport's slot name included: an
  interned name per transport was never freed.
- **Policy is fixed once open.** Once the whole construction is done (a
  subclass's `__init__` included), setting or deleting an attribute of a
  `Client` or `Transport` raises. `derive()` makes a client with other
  policy. `params` is kept as an immutable copy of pairs, and a shared
  client freezes its middleware tuple and every layer of the composed
  chain, with its closure cells. What a cell holds is frozen only when it
  is the layer below or a small value of an exact builtin type (a number,
  `None`, a str or bytes up to 256 bytes, a tuple of up to 16 such): state
  a middleware rebinds (a cache it resets, a large value it replaces) stays
  free to go. The metaclass derives from `ABCMeta`, so a client can be an
  abstract base too.
- **A response on another loop.** Reading or closing it there raises
  `ForeignLoopError` before anything changes: every read path (`body`,
  `iter_bytes`, `iter_lines`, `iter_events`, each piece) and every close
  runs the body's `check_loop()` before it touches the decoder, a buffer,
  or the response's flags, and so does the exit of a `stream()` block. So
  the owning loop still reads every byte and closes it, and its connection
  goes back to the pool. Every body has `check_loop()`, the in-memory
  `AppTransport` ones too. A body without one is never read (fail closed),
  but `aclose`, an abort and the exit of a `stream()` block still close it,
  so its connection and the stream's generator are not left open.
  A finished response (`content` read) is plain data that any loop may read.
- **Constants.** A function from a `.pyc` holds mortal constants: floats,
  tuples, slices, and the keyword names of every call. Each use writes their
  refcount. `freeze_code(globals())` at the end of each module on the
  request path makes them immortal (owned by the importing thread, before
  any other thread can run the code).
- **Module names.** asyncio functions are imported by name. Plain URLs are
  checked and split in C (`plain_url`, `split_plain`): `urllib.parse.urlsplit`
  and `quote` keep process-wide caches behind a lock, and every loop queued
  on them. Other URLs take the urllib path as before. The user agent is made
  once.
- **The check.** `benchmarks/client/hotpath.py` records the lines one
  request runs and lists every load among them that writes the refcount of a
  shared object. Before stage 4 it listed 28 to 33 per request; now none in
  Stario's code. The gated test module runs it. What is left is in asyncio's
  own loop (`time.monotonic`, `futures.Future`, `events.Handle`, reached
  through module names).

### Who owns what

| State | Owner | Access |
| --- | --- | --- |
| Policy: base URL, default headers, timeouts, redirect rule, middleware chain | The `Client`, frozen when it opens | Read from any thread, no lock. Changing it after opening is refused; `derive()` makes a new client. |
| Transport settings, proxy settings, the TLS context | The `Transport`, frozen when it opens | Read from any thread, no lock. The context is built once and never changed. |
| Connections, their llhttp parser or nghttp2 session, the per-origin table and pool, the connection limit | **Each worker loop** | Only that loop's thread touches them. Stored on the loop object: no lock and no dictionary shared between threads on the request path. |
| Deadlines | That loop's `Connections` tick | As for the server: one clock per loop. |
| A `Request`, and a `Response` being read | The task that made it | A finished `Response` is plain data and may cross threads. A stream may not: reading it from another loop raises. |
| Cookie jar | The `Client`, shared by all loops | The only shared state that changes. Readers take the current snapshot with no lock; a response that sets a cookie builds a new snapshot and swaps it in under a `threading.Lock`, held for the swap only and never across an `await`. |
| Closed flag | The `Client` | Set once. A request after it raises. |

What follows from that table:

- **A request never changes threads.** It is written, sent and read on the
  loop of the handler that made it. There is no hop to a "client thread", so
  outside calls scale with the worker loops, and no `Task` or `Future` is
  ever touched from a second thread.
- **"One connection per origin" means per loop.** With N worker loops a busy
  origin has up to N HTTP/2 connections, and each loop has its own HTTP/1.1
  pool. A loop that never calls an origin opens nothing. One
  connection shared by all loops would need a thread hop for every request
  and would put all outside I/O on one core; it is not offered.
- **Default headers are a snapshot.** `Headers` is not shared between
  threads, so the client keeps its defaults as immutable pairs and builds a
  fresh `Headers` for each request.

### Closing

Connections can only be closed by the loop that owns them, and bootstrap
teardown runs on thread 0 after the workers have stopped. So there are two
closers, both safe to run twice:

- **The owning loop, at drain.** Client connections are registered with the
  loop's `Connections` registry beside the server's. When a worker drains, it
  closes its idle client connections at once and the busy ones when their
  handlers finish or are cancelled. No worker loop stops with a client socket
  open.
- **`Client` exit.** It sets the closed flag, closes what the current loop
  owns, and asks any other loop that is still running to close its share with
  `call_soon_threadsafe`, swallowing the error from a loop that has already
  closed. It waits for those with a deadline and holds no lock while waiting.
  A loop opens its state under the lock that the close takes to list the
  states, so a close on another thread either closes the new state or the
  loop sees the transport closed. A client closes the transport only when it
  made it; a transport passed in is closed by its owner.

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

### Rules for code on top

- **Middleware runs on N loops at once.** State it shares (a token being
  refreshed, a rate limit) needs a `threading.Lock` held only around the
  change, never across an `await`. An `asyncio.Lock` or `asyncio.Semaphore`
  belongs to one loop, so it limits per loop, not per process.
- **A stream stays on its loop.** Hand the data on through `Relay`, which is
  Stario's one way to wake another thread's handler.

### Proof

`TestClient` and the in-memory transport stay single-loop, and the suite does
not need a free-threaded build. A gated module (skipped unless the GIL is
really off) adds: N loops sharing one `Client` against a loopback server over
HTTP/1.1 and HTTP/2; a shared cookie jar written from every loop; close from
thread 0 while other loops are mid-request; thread-local pool recycling; a
run under the thread sanitizer; and a scaling check like the one markup has:
N loops calling out through one client must do close to N times the work of
one.

Checked on 3.14.0t with OpenSSL 3.5: one client `ssl.SSLContext` and one
server context shared by 8 threads completed 3,200 parallel in-memory
handshakes with ALPN and no error, and importing `ssl` left the GIL off. So
the transport builds one context and every loop uses it. The gated module
repeats this check.

## 8. Memory budget

Measured on 8 December on one machine: a bare interpreter is 19 MB, `import
asyncio` brings it to 27 MB, and any Stario import brings it to 37 MB,
because every Stario module loads the rest (191 modules).

### What stage 5 changed

Stage 5 (9 December) untangled the imports:

- Every Stario package (`stario`, `stario.http`, `stario.http.client`,
  `stario.markup`, `stario.datastar`, `stario.telemetry`, `stario.testing`,
  `stario.forms`) imports none of its submodules when it loads. A name
  loads on first use, through a module `__getattr__` (`stario._lazy`), and
  is cached in the package. Type checkers read the names, and the
  submodules that were attributes (`stario.markup`, `stario.http.dispatch`),
  from an `if TYPE_CHECKING:` block and see no `__getattr__`, so pyright,
  mypy and pyrefly accept them and flag a misspelt name. The submodules
  that were attributes stay attributes at run time too.
- That also removes the import cycles between each package and its
  submodules. Importing `pkg.sub` first imports `pkg` while holding the
  lock of `pkg.sub`; a `pkg` init that imported `pkg.sub` deadlocked
  against it when two threads made their first use at once (importlib
  raises `_DeadlockError`). The module graph now has no cycle, and a test
  checks that.
- The version is read from the installed metadata when `stario` is
  imported, as before, but without `importlib.metadata` (3.5 MB of `email`,
  `zipfile`, `pathlib` and more). A copy with no metadata still fails at
  import.
- `exchange` and `protocol` no longer import the server's Python modules at
  init. They bind the handler, telemetry and redirect names when an `App`
  is made, once, under a lock, and publish them with a release store, as
  the router's names now are too. So the client imports both extensions
  without the server.
- The client reads `Set-Cookie` lines through `stario._cookie_wire`, not
  `stario.cookies` (`hashlib`, `hmac`). `stario.json` reads the GIL state
  without `sysconfig`. `pathlib` is imported only by `env_path`.

Resident memory (RSS) of a fresh process, and its modules, on an Apple M1,
with the `.pyc` files written (an earlier draft of this table measured a
tree without them, which adds the compiler's memory to every Stario
module). `tests/test_import_memory.py` measures the same over `import
asyncio`:

| Entry point | 3.14 before | 3.14 after | 3.14t before | 3.14t after |
| --- | ---: | ---: | ---: | ---: |
| Bare interpreter | 21.1 MB, 86 | 21.0 MB, 86 | 24.1 MB | 24.1 MB |
| `import asyncio` | 27.0 MB, 157 | 27.0 MB, 157 | 30.4 MB | 30.4 MB |
| `import stario` | 34.3 MB, 271 | 22.1 MB, 89 | 40.2 MB | 24.9 MB |
| `import stario`, an `App` and a route | 34.4 MB, 271 | 30.5 MB, 197 | 40.1 MB | 34.6 MB |
| The client alone (`from stario import Client`) | 36.8 MB, 293 | 31.1 MB, 210 | 42.9 MB | 35.2 MB |
| `from stario.testing import TestClient` | 39.4 MB, 318 | 32.6 MB, 240 | 45.0 MB | 37.9 MB |
| An app with a running server, one request served | 34.9 MB, 271 | 31.6 MB, 208 | 40.6 MB | 36.5 MB |

`import stario` no longer imports `asyncio`, so it sits below that line.

### The budgets

Each is guarded by a test that runs in a fresh process. The module sets
are checked strictly everywhere. The memory ceilings are tight only where
they were measured (platform, machine, implementation, full Python version
and build): the measured numbers plus 0.25 MB traced (one more module of
about 0.3 MB fails) and 0.8 MB RSS. The standard library's cost moves
between patch releases and platforms, so elsewhere the ceilings are wide
and only catch a whole server or client being loaded:

1. **`import stario` loads nothing else**: not `asyncio`, `pathlib`,
   `importlib.metadata` or `sysconfig`; 0.75 MB over `asyncio` (`typing`).
   What a server imports (its handler names, an `App` with a route) loads
   no client module: 4.8 MB RSS and 3.1 MB traced over `asyncio` (3.14t:
   6.2 and 4.7), against 7.4 and 5.7 before. `tests/test_import_memory.py`.
2. **The client alone loads no server module**, nor `pathlib`, `hashlib`,
   `importlib.metadata` or `sysconfig`: 4.2 MB RSS and 2.6 MB traced over
   `asyncio` (3.14t: 5.0 and 3.2; 3.13: 3.7 and 2.1), against 9.8 and 6.8
   before. The proposed 3 MB is not met, and cannot be without harm. The
   standard modules it needs cost 1.8 MB (`typing` 0.6, `urllib.parse`
   with `ipaddress`, `json`, `http.cookies`, `email.utils`, `uuid`); the
   four extensions (`client`, `exchange` for `Headers`, `protocol` for the
   loop's tick, `codecs` for decoding) 1.9 MB with their libraries; the
   client's own Python code about 0.5 MB. The budget is **5 MB RSS and 2.9
   MB traced over `asyncio`** (3.14t: 5.8 and 3.45). A first request
   imports nothing: the client also loads the executor module and the
   `idna` codec that asyncio's first host lookup would import (50 KB).
3. **A connection and a stream have a measured cost** (RSS per item, 16 KiB
   pages; `tests/client/test_memory.py`): an idle HTTP/1.1 connection 2 to
   8 KB in cleartext and about 324 KB over TLS on asyncio's loop (256 KiB
   of it is asyncio's read buffer, see below); an idle HTTP/2 connection
   23 to 30 KB in cleartext and about 349 KB over TLS; an open HTTP/2
   stream 2 to 5 KB. A compressed stream
   also holds its decoder: a zstd decoder is about 100 KB. With N worker
   loops an origin can hold N connections, so these numbers are multiplied
   by the loops that call out.

### Where an idle connection's memory goes

80% of an idle TLS connection is asyncio's TLS layer: `SSLProtocol` reads
the socket into `bytearray(256 * 1024)`, which writes zeros over all of
it, so every connection keeps 256 KiB resident from its first moment, on
asyncio's own loops. uvloop has its own TLS layer, whose buffer is
allocated without being written.

Stage 5 replaced that buffer with one that was never zero-filled, through
a subclass of `SSLProtocol` and a copy of the steps of
`BaseEventLoop.start_tls`. The second review (December 2026) took it out
again: it depended on private attributes of asyncio's TLS layer behind a
version gate, it handed uninitialised memory to Python, uvloop never ran
it, and decision 6 says CPython's TLS layer is used as it is. The client
calls `loop.start_tls` and nothing else.

What is left of a TLS connection besides that buffer is OpenSSL's state
and buffers (the `ssl` module does not let them be released when idle);
of an HTTP/2 connection, the nghttp2 session (about 20 KB). The llhttp
parser, the client protocol and the pool entry are a few KB.

In the harness (`bench.py --quick`, TLS, asyncio's loop) one idle
connection is 0.32 MB and 100 open HTTP/1.1 streams (100 TLS connections)
are 31.9 MB. HTTP/2 carries 100 streams on one connection for 0.8 MB.

A Stario server that terminates TLS itself keeps the same 256 KiB per
connection: its connections use asyncio's `SSLProtocol` too. Apps behind a
proxy that terminates TLS (Caddy under Yard) do not pay it.

## 9. The benchmark

`httpx` is the bar, with `http2=True` and its `h2` extra, on the same run as
Stario's client, added to `benchmarks/`:

- requests per second and latency: small JSON, a 50 KB page, 100 concurrent
  requests to one origin, over HTTP/1.1 and HTTP/2, with TLS;
- time to first byte on a new connection and on a reused one;
- a server-sent stream of 10,000 events;
- memory: import, an idle connection, 100 open streams;
- the same lines with `STARIO_THREADS` at 1 and at the core count, on 3.14
  and on 3.14t.

The first run of the harness (`benchmarks/client/`, an Apple M1, TLS, one
origin) set the scale: `httpx` did about 1,500 requests a second for a small
JSON body at concurrency 1 and about 500 over HTTP/1.1 at concurrency 100;
`aiohttp` did about 11,000 and 19,000. On memory `httpx` is the lighter one:
5.7 MB to import against 18 MB, and 7 KB per open HTTP/2 stream against 356 KB
per open `aiohttp` connection.

So the gate has two parts. On speed the client must beat `httpx` on every
line and be at least level with `aiohttp` over HTTP/1.1. On memory it must
use no more than `httpx`.

### What stage 6 measured

Stage 6 (9 December) ran the full harness before and after, over TLS, 5
rounds of 3 seconds, on the same M1 (load 2). The table is in
`docs/client-plan.md`. The result:

- **Speed: met on every line.** Every request line and both first-byte
  lines beat `httpx` (10 to 61 times on requests), and `stario h1` beats
  `aiohttp` on each of them (1.19 to 1.48 times).
- **Server-sent events: met, after two changes.** The lanes did not do
  equal work: `httpx` and `aiohttp` only counted lines. Now each lane
  parses every event to (event, data, id): the two others feed their
  library's own lines to the WHATWG decoder of `httpx-sse`, and the
  harness checks the last event. Then `iter_events` moved to C
  (`EventReader` in `stario_cython.client`). The Python reader searched the
  whole buffer for `\r\n\r\n` once per event and copied the rest of the
  buffer each time, so most of its time went to `bytes.find`. Events per
  second now: 2.16 M over HTTP/1.1 and 1.93 M over HTTP/2, against 1.01 M
  and 655 k for `httpx` and 411 k for `aiohttp`.
- **Memory: met for import, not for the three other lines.** An open
  HTTP/1.1 stream is a TLS connection, and Stario's cost about twice what
  `httpx`'s does at stage 6 (127 KB against 58; 319 KB since the second
  review took the lean read buffer out, see section 8). The cause is asyncio's TLS layer,
  not the client's own objects. Measured per connection on plain asyncio
  (64 connections, RSS): asyncio's `SSLProtocol` as stage 5 left it 90 KB;
  the `ssl.SSLObject` and `MemoryBIO` stream that `httpx` runs on (anyio)
  46 KB. A smaller read buffer (16 KiB in place of 256 KiB) saved 10 KB of
  126 and was dropped. Meeting this line needs a TLS layer of the
  client's own on `ssl.SSLObject`, as anyio has: a security-sensitive
  change for its own stage and review. An open HTTP/2 stream reads 9 KB
  against 7: the same allocations are kept as before (tracemalloc, malloc
  in use), and the 1 to 2 KB is heap layout. An idle connection (+0.06 MB
  against +0.03 to +0.05) is inside the noise of `ps` on macOS.

The review of stage 6 changed the rules to WHATWG's exactly, with a limit
(section 3). The rules the readers had until then were inherited from the
first `TestClient` and never written down: an event ended at `\n\n` or
`\r\n\r\n` only, a CR alone ended nothing, a line that started with a
space continued the last data line (and joining those lines was
quadratic), all spaces after the colon were dropped, field names were
stripped, events with no data were yielded as `{}` or `{"event": ...}`,
and `id` was not carried over. Stario 5.9's `TestClient` shipped those
rules in `TestStreamResponse.iter_events` (`TestClient.stream`), so 5.10
keeps them there, deprecated, in linear time (section 11).

## 10. Left out, and what sits on top

Left out: HTTP/3, WebSockets, SOCKS proxies, a sync API, response caching,
cookie persistence to disk, and a public-suffix list for the cookie jar. Each
can be added without changing the surface above.

Calls to model vendors (Anthropic, OpenAI and others) are a separate package
built on this client. Stario holds no vendor rules, as it holds no Datastar
rules outside `stario.datastar`. Vendor APIs also change far more often than
HTTP. What that package needs is all in section 3: a JSON POST, headers, a
deadline, events from a stream, cancellation, and a middleware for retries on
429 and 5xx.

The `stario-outside-api` skill in `stario-create` would move from `httpx` to
this client and to fake apps in tests.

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
   `AppTransport`, `Client.build_request`, `merge_headers`), and both go
   in 6.0. Their code moved to `_wire` and `_request`; the public modules
   are shims. No app in Mono imports them. `TestClient` used the normal
   way does not warn.
2. **The caller rules are final, with no compatibility path.** A client
   with `base_url` takes paths only: a scheme, `//`, a backslash or a dot
   segment raises. Default headers and credentials do not follow a
   redirect to another origin. An `https` to `http` redirect is not
   followed.
3. **The server keeps cancelling a handler on an HTTP/2 `RST_STREAM`.** It
   is the rapid-reset protection, and it stays as it is.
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

The order of work and the proof are in `docs/client-plan.md`.
