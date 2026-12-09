# Client benchmark

Compares Stario's HTTP client (`from stario import Client`; HTTP/1.1 only so far)
with `httpx` and `aiohttp` against one local origin. It implements section 9
of [`docs/client-design.md`](../../docs/client-design.md). The `httpx` and
`aiohttp` lanes run today. The two Stario lanes switch on by themselves when
`from stario import Client` imports, and until then the report lists them as
skipped with the reason.

## Run it

The benchmark libraries are not project dependencies, so `uv run` adds them
for one run:

```bash
cd projects/stario
uv sync --all-extras          # once; builds the Cython extensions
uv run --with 'httpx[http2]' --with aiohttp python benchmarks/client/bench.py
```

A full run takes under 10 minutes and prints a Markdown table to stdout. It
also writes every individual run to a JSON file (`--json PATH`, default
`bench-<time>.json` in the current directory) together with the machine, the
Python version and the library versions. Close other work first.

| Flag | Effect |
| --- | --- |
| `--quick` | 2 rounds of 0.5 s, 1 memory round. A smoke test; do not quote the numbers. |
| `--rounds N`, `--duration S` | Rounds, and seconds per load case and round (default 5 and 3). |
| `--cleartext` | `http://` instead of TLS. HTTP/2 lanes use prior knowledge. |
| `--lanes 'httpx h1,aiohttp h1'` | Only these lanes. Names: `httpx h1`, `httpx h2`, `aiohttp h1`, `stario h1`, `stario h2`. |
| `--no-memory` | Skip the per-process memory runs. |
| `--streams N` | Open streams for the memory test (default 100). |

The exit code is 1 when any response had a wrong status or size.

## What runs

`server_app.py` is a Stario app that `bench.py` starts as a subprocess, with
`STARIO_TRACER=noop`, `STARIO_THREADS=1`, compression off and the host pinned
to `127.0.0.1`. It has `/json` (56 bytes), `/page` (exactly 50 KiB of HTML),
`/events/{n}` (n server-sent events, then the stream ends) and `/hold` (one
event, then the stream stays open until the client leaves).

HTTP/1.1 and HTTP/2 share a port. Over TLS, ALPN picks (`h2` first). In
cleartext the server sniffs the HTTP/2 preface, so a client with prior
knowledge gets HTTP/2 on the `http://` listener and the server needs no
setting (checked with `curl --http2-prior-knowledge`). `bench.py` generates a
throwaway certificate with `openssl` into a temp directory (a self-signed
certificate for `localhost` and `127.0.0.1`, valid for 2 days) and deletes it
on exit. Nothing is written to the repo.

| Lane | Library | Protocol | Notes |
| --- | --- | --- | --- |
| `httpx h1` | httpx | HTTP/1.1 | `AsyncClient(http2=False)` |
| `httpx h2` | httpx with `h2` | HTTP/2 | `AsyncClient(http2=True)`; ALPN picks `h2` |
| `aiohttp h1` | aiohttp | HTTP/1.1 | `ClientSession` with a `TCPConnector`. aiohttp has no HTTP/2. |
| `stario h1`, `stario h2` | `stario.Client` | HTTP/1.1, HTTP/2 | `Transport(http2=False / True)` |

Each lane is a small class in `lanes.py` with the same methods: `get`,
`first_byte`, `events`, `hold`, `open`, `close`. After a streamed response
the harness checks that the library reports the protocol the lane is meant to
measure, so an HTTP/2 lane that quietly fell back to HTTP/1.1 fails the run.

## What each number means

All times are measured on the client side of loopback.

- **req/s, p50, p99.** Workers (1 or 100) send `GET` in a loop for the
  duration and each reads the whole body. req/s is completed requests over
  elapsed time. p50 and p99 are per-request latency from the call to the end
  of the body. A round gives one value; the table shows the median over the
  rounds. **spread** is (max - min) / median over the rounds: when it is large,
  the machine was noisy and the number should not be trusted.
- **Time to first byte.** The time from the call until the library hands back
  the response head (`client.stream(...)` entering, `session.get` returning).
  *New connection*: a fresh client for every sample, so it includes TCP, TLS
  and, for HTTP/2, the settings exchange. Client construction is not timed.
  *Reused*: the same warm client, connection already open.
- **events/s.** One `GET /events/10000`. The client parses all 10,000
  events to the same result, (event, data, id), and the harness checks the
  count and the last event. The figure is events divided by the time of the
  whole stream (median of 3 repetitions in a round). `httpx` and `aiohttp`
  have no server-sent events parser, so their lanes feed their library's
  own lines (`aiter_lines()`, `async for line in response.content`) to
  `EventDecoder` in `lanes.py`: the WHATWG decoder of `httpx-sse`, written
  out so the run needs no extra package. `stario` uses `iter_events()`.
  Until client stage 6 the two other lanes only counted lines, so the
  lanes did not do equal work.
- **Memory.** Each lane runs in its own fresh process, in plain `asyncio`, so
  lanes do not pollute each other.
  - *peak after import*: `ru_maxrss` right after importing the library, and
    *import over bare*: the same figure minus a process that only imported
    `asyncio` and `ssl`.
  - *+1 idle connection*: RSS added by one finished request whose connection
    stays open. A first client makes one request before and stays open, so
    lazy imports are already paid and the memory of the first connection
    cannot be reused.
  - *+100 streams*: RSS added by opening 100 `/hold` streams at once, after
    the first connection. On HTTP/1.1 that is 99 more connections. On HTTP/2
    it is 100 streams on one connection. *KB per stream* divides this by 100.

## Fairness rules

1. Same origin, same bytes. Compression is off on the server, and every lane
   sends `accept-encoding: identity` and the same `user-agent`.
2. Each lane follows its library's documented way: one long-lived client, no
   per-request client, TLS verification **on** with the generated certificate
   as the only CA (`ssl.create_default_context(cafile=...)`). No lane
   disables verification.
3. Connection limits do not decide the result. HTTP/1.1 pools are sized to
   200 connections on every lane (`httpx` defaults to 20 kept alive, which
   would measure reconnects, not the client). HTTP/2 lanes use one connection,
   as each library does.
4. Warm up before timing: 1 s of the same load per case, and a discarded
   stream for the events. Process and server start-up are never inside a
   throughput figure.
5. A response counts only with status 200 and the exact body size. Anything
   else, or an exception, is an error. The table shows `ERRORS` next to the
   number, the JSON holds the first message, and the exit code is 1.
6. Rounds: the load generator runs one lane at a time, in a new client for each
   round. The lane order rotates every round, so no lane always runs first or
   last. Every figure is the median of the rounds.
7. The event loop is `uvloop` when it is installed (a Stario dependency),
   for all lanes.

## Known limits

- **The load generator shares the machine with the server.** Both run on
  loopback on the same cores. The client and the generator are one Python
  process on one core, so req/s is mostly the client's own CPU cost, which
  is what the benchmark is for. The server is a single thread (`STARIO_THREADS=1`).
  An absolute number does not carry to another machine; ratios between lanes do.
- Loopback has no latency and no loss. Time to first byte on a new connection
  has no round trips to hide. A real network favours HTTP/2 over HTTP/1.1.
- One origin and one path per case, two fixed payloads, 4 request shapes. No
  request bodies, redirects, cookies or proxies.
- Memory comes from RSS. On macOS it is read with `ps`, so figures under about
  0.1 MB are noise (the "+1 idle connection" column is near that). On Linux it is read from `/proc`.
- The process-level numbers use plain `asyncio`, not `uvloop`.
- Not measured yet: the design asks for `STARIO_THREADS` at 1 and at the
  core count, and for Python 3.14 and 3.14t. This harness runs one build at a
  time (whichever `uv run` selects) and only the server uses `STARIO_THREADS`
  (pinned to 1). The client side of the thread comparison needs the client.
- The `stario h1` lane runs since client stage 2 (real connections, HTTP/1.1
  pool), with no change to `StarioLane`. `stario h2` waits for stage 3: until
  then the transport speaks HTTP/1.1 only, so the harness's protocol check
  fails that lane. Run `--lanes 'httpx h1,aiohttp h1,stario h1'`.
- A directory named `results/` is ignored by git (`benchmarks/.gitignore`), so
  JSON files written there stay local. Keep a baseline outside the repo, or
  quote the table in the change that needs it. Spread between rounds can reach
  40% on a busy laptop: read the ratios, not the digits.
