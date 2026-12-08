# An HTTP client in Stario

Status: design, December 2026. Nothing here is built. This note proposes the
client's public surface and the change to `TestClient`, and keeps the reasons.
Section 9 lists what is still to decide.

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
  +14 MB, the `anthropic` SDK +68 MB, `pydantic_ai` +37 MB. Four apps call
  out today.

## 2. What the client must be

- **Async only.** One way to call, the same as handlers.
- **HTTP/2 first.** Over TLS it offers `h2` and `http/1.1` and uses what the
  server picks. One connection per origin carries every concurrent request,
  so there is no pool to tune and no handshake per parallel call.
- **Safe by default.** Certificates are checked, redirects are not followed,
  every exchange has a deadline, and a response has a size limit.
- **Free when unused.** `import stario` must not load the client, and
  `import stario.client` must not load routing, markup or Datastar.
- **The same in tests.** `TestClient` is this client on an in-memory
  connection. There is one request writer and one response reader.

## 3. Public surface

The surface is the one `TestClient` already has, which 20 apps' tests use
today. Nothing new has to be learned.

```python
from stario.client import Client

async def bootstrap(app: App, span: Span):
    async with Client(base_url="https://api.example.com", timeout=30.0) as api:
        Books(api).register(app)
        yield
```

A client is opened in bootstrap and passed to the objects that use it, like a
database. It is never module state.

### Requests

```python
response = await api.get("/books", params={"q": q}, span=c.span)
response = await api.post("/books", json={"title": title}, timeout=10.0)
response.status_code, response.headers, response.content, response.text
response.json(), response.ok, response.raise_for_status()
```

`request`, `get`, `query`, `head`, `post`, `put`, `patch`, `delete` and
`options` take what `TestClient` takes: `params`, `headers`, `cookies`,
`json`, `data`, `files`, `content`, `follow_redirects`, `timeout`. `content`
also accepts an async iterator of bytes, for an upload that is not in memory.

### Streams

```python
async with api.stream("POST", "/v1/messages", json=payload, idle_timeout=30.0) as response:
    async for event in response.iter_events():   # server-sent events
        ...
```

`stream` returns as soon as the headers arrive. `iter_bytes`, `iter_events`
and `body` read the rest. Leaving the block ends the exchange: on HTTP/2 the
stream is reset and the connection stays; on HTTP/1.1 the connection closes.
Cancelling the task does the same.

### Settings

| Setting | Default | Reason |
| --- | --- | --- |
| `timeout` | 30 s | Caps one whole exchange, as `TestClient.request_timeout` does. |
| `connect_timeout` | 10 s | A dead host fails fast, whatever the exchange timeout is. |
| `idle_timeout` (streams) | none | A long stream that stops sending is caught without capping its length. |
| `follow_redirects` | `False` | A redirect can send credentials to another host. `TestClient` keeps `True`. |
| `max_response_bytes` | 10 MiB | Same number as the server's request body limit. Streams are not limited. |
| Cookie jar | off | A service client is not a browser. `TestClient` keeps it on. |
| `tls` | system trust store, TLS 1.2+ | `ssl.create_default_context()`. No `certifi` dependency. |
| `http2` | `True` | `False` forces HTTP/1.1. |

There is no pool size setting. An HTTP/2 origin gets one connection and a
second one only when the server's stream limit is reached. An HTTP/1.1 origin
gets up to 8.

### Errors

| Error | When |
| --- | --- |
| `TimeoutError` | A deadline passed (the builtin, as `TestClient` raises today). |
| `ConnectError` | DNS, TCP or TLS failed before a request was sent. |
| `ProtocolError` | The peer broke HTTP, or reset the stream. |
| `ResponseTooLarge` | The body passed `max_response_bytes`. |
| `StatusError` | `raise_for_status()` on a 4xx or 5xx; it carries the response. |

All but `TimeoutError` derive from `ClientError`. `raise_for_status` raises
`RuntimeError` today; `StatusError` would subclass it, so existing tests hold.

### Retries

The client retries only what HTTP guarantees was not processed: a request
sent on a connection the server had just closed, or a stream the server
refused (`REFUSED_STREAM`, or a stream id above `GOAWAY`'s last id). It does
this once, silently, for any method. It never retries on a status code:
whether a 429 or a 503 is safe to repeat is the caller's knowledge.

### Tracing

Stario passes spans by hand and uses no context variables, so the client does
the same. With `span=c.span`, a request is a step named `client.request`
with the method, origin, path, status, protocol, bytes and time to first
byte. Without it there is no span and no cost. The query string and headers
are not recorded: they carry keys.

## 4. `TestClient` on the same client

`TestClient` keeps its constructor, its methods and its response types. What
changes is underneath:

| Today | After |
| --- | --- |
| `request_bytes` writes HTTP/1.1 by hand | The client's request writer |
| `ResponseReader` parses status, headers, lengths and chunks in Python | The client's response parser (llhttp, nghttp2) |
| `prepare_request`, `encode.py`, `cookies.py`, redirect loop | Move into the client; `testing` imports them |
| `MemoryTransport` holds one side | A pair: the client protocol on one end, `HttpProtocol` on the other |
| HTTP/1.1 only | `TestClient(..., http2=True)` runs the server's HTTP/2 path |

The client reaches a host through one function, `connect(origin)`, that
returns a transport. The default opens TCP and TLS. `TestClient` supplies one
that builds the in-memory pair for its app. Everything a test can see that a
real client cannot (the handler task, the request span id, `disconnect`,
`exchanges`) stays in `stario.testing`, fed by that connector.
`TestResponse` and `TestStreamResponse` become the client's response types
plus `span_id`.

The same connector is public for one more use: **a fake outside service is a
Stario app.**

```python
async with Client(base_url="https://api.vendor.com", app=fake_vendor) as api:
    ...   # the code under test calls the vendor; the fake answers in memory
```

That replaces `httpx.MockTransport` in app tests with handlers, which is the
thing Stario users already know how to write.

Rules for the change:

- **Stario's own tests and every app's tests pass unchanged.** That is the
  gate. `TestClient` stays HTTP/1.1 by default through 5.x; the default can
  move to HTTP/2 in 6.0.
- **Virtual time still works.** See section 5.

## 5. How it fits the core

- **One clock per loop.** The client's deadlines (connect, exchange, idle,
  keep-alive) are fields on the same `Connections` tick the server uses. No
  `TimerHandle` per request, and `VirtualTimeLoop` tests of client timeouts do
  not wait. (`docs/time-design.md`)
- **One loop per thread.** A `Client` is built once in bootstrap and shared.
  Its connections belong to the loop that opened them, so each worker loop has
  its own, and nothing crosses threads on the request path.
  (`docs/free-threading.md`)
- **Cython.** A new extension, `stario_cython.client`: a client protocol on
  the existing `HttpConnection` base, llhttp in response mode, an nghttp2
  client session (`nghttp2_session_client_new`, `nghttp2_submit_request`, and
  a data provider for request bodies; the callbacks are the ones the server
  already binds). It is its own extension so a server that never calls out
  does not load it.
- **Shared, not copied.** `Headers`, cookie parsing, `stario.json`, the
  zstd, Brotli and gzip codecs, and the TLS rules.
- **Datastar stays out.** `iter_events` reads server-sent events as HTTP
  defines them. Reading Datastar events from them stays in `stario.datastar`
  and `stario.testing`.

## 6. Memory budget

Measured today on one machine: a bare interpreter is 19 MB, `import asyncio`
brings it to 27 MB, and any Stario import brings it to 37 MB, because every
Stario module loads the rest (191 modules).

Budgets this design commits to, each guarded by a test:

1. `import stario` does not import `stario.client`, and the server's import
   memory does not grow.
2. `import stario.client` alone stays within 3 MB of `import asyncio`.
3. An idle HTTP/2 connection and an open stream each have a measured cost,
   written into `benchmarks/RESULTS.md`, compared with `httpx` on the same run.

Budget 2 needs the import graph untangled first: today the Cython modules
pull in the whole package. That work also lowers the 10 MB every app pays,
and is worth doing on its own.

## 7. Left out

Proxies, HTTP/3, WebSockets, a sync API, response caching, auth helpers
beyond a header, cookie persistence, retries by status code, and HTTP/2
server push (refused). Each can be added without changing the surface above.

## 8. What sits on top, outside Stario

Calls to model vendors (Anthropic, OpenAI and others) are a separate package
built on this client. Stario holds no vendor rules, as it holds no Datastar
rules outside `stario.datastar`. Vendor APIs also change far more often than
HTTP. What that package needs from the client is all in section 3: a JSON
POST, headers, a deadline, events from a stream, and cancellation.

The `stario-outside-api` skill in `stario-create` would move from `httpx` to
this client and to fake apps in tests.

## 9. To decide

1. **Names.** `stario.client.Client`, or `stario.http.Client` beside `App`.
2. **Cleartext HTTP/2.** The server recognizes the HTTP/2 preface on a plain
   connection. Should the client use it for `http://` origins (app to app on
   one host), or stay on HTTP/1.1 without TLS?
3. **`follow_redirects` and the cookie jar** differ between `Client` and
   `TestClient` in this design. One default for both is simpler to explain;
   two is safer for real calls.
4. **Release.** An addition in a 5.x minor, with the `TestClient` swap in
   the same release or the one after.
5. **Proof before release.** Proposed: the existing suites unchanged; client
   against server over memory and loopback, HTTP/1.1 and HTTP/2, with and
   without TLS; malformed responses against the parser; an opt-in run against
   real hosts; the three memory budgets.
