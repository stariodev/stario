# Client benchmark

These scripts measure Stario's HTTP client (`from stario import Client`).
`bench.py` compares it with `httpx` and `aiohttp`. The other scripts check
one property of the client each. The reasons for the gate are in section 9
of [`docs/client-design.md`](../../docs/client-design.md).

Result of the full run (Apple M1, TLS, median of 5 rounds): 100 small JSON
requests at a time run at 31,970 requests/s with Stario, 521 with `httpx` and
21,588 with `aiohttp`. Server-sent events run at 2.16 M events/s, against
1.01 M for `httpx`. Absolute numbers do not carry to another machine. Ratios
between lanes do.

## Scripts

| Script | What it measures |
| --- | --- |
| `bench.py` | Requests per second, latency, time to first byte, events per second and memory, for each lane. |
| `inproc.py` | Cost per call of the client's code paths, in memory and on loopback. It compares two builds on one machine. |
| `scaling.py` | Whether one shared `Client` scales with the number of loops. It needs a free-threaded build. |
| `hotpath.py` | Which shared objects one request touches. It lists loads that write a reference count. |
| `server_app.py`, `lanes.py` | The origin that `bench.py` starts, and one small class per library. |

## Run them

Run every command from the repository root.

```bash
uv sync --all-extras          # once; builds the Cython extensions
uv run --with 'httpx[http2]' --with aiohttp python benchmarks/client/bench.py
uv run python benchmarks/client/bench.py --quick   # smoke test, no numbers to quote
uv run python benchmarks/client/inproc.py          # all cases
uv run python benchmarks/client/inproc.py h2_      # cases by prefix
uv run python benchmarks/client/inproc.py --no-loopback
.venv-ft/bin/python benchmarks/client/scaling.py
.venv-ft/bin/python benchmarks/client/scaling.py --loops 1,2,4 --protocols h2 --tls
.venv-ft/bin/python benchmarks/client/hotpath.py          # Stario's code only
.venv-ft/bin/python benchmarks/client/hotpath.py --all    # the standard library too
```

`.venv-ft` is a free-threaded (3.14t) virtual environment with this
checkout built in it.

A full `bench.py` run takes under 10 minutes. It prints a Markdown table and
writes every run to a JSON file (`--json PATH`). Close other work first.

| `bench.py` flag | Effect |
| --- | --- |
| `--rounds N`, `--duration S` | Rounds and seconds per case and round (default 5 and 3). |
| `--cleartext` | `http://` instead of TLS. HTTP/2 lanes use prior knowledge. |
| `--lanes 'httpx h1,aiohttp h1'` | Only these lanes: `httpx h1`, `httpx h2`, `aiohttp h1`, `stario h1`, `stario h2`. |
| `--no-memory` | Skip the memory runs. |
| `--streams N` | Open streams for the memory test (default 100). |

The exit code is 1 when a response had a wrong status or size.

## Read the numbers

- **req/s, p50, p99.** Workers (1 or 100) send `GET` in a loop. Each reads the
  whole body. The table shows the median over the rounds. **spread** is
  (max - min) / median: when it is large, the machine was noisy.
- **Time to first byte.** Time until the response head arrives. *New
  connection* includes TCP and TLS. *Reused* uses a warm client.
- **events/s.** One stream of 10,000 events. Every lane parses each event to
  (event, data, id).
- **Memory.** Each lane runs in a fresh process with plain `asyncio`.
  *+1 idle connection* and *+100 streams* are RSS added. On macOS, RSS comes
  from `ps`, so figures under 0.1 MB are noise.
- **Limits.** The load generator and the server share the machine, on
  loopback. Spread can reach 40% on a busy laptop. Read the ratios.
- **Fairness.** Same origin and bytes, compression off, TLS verification on,
  one long-lived client per lane, 200-connection pools, a warm-up, and the
  lane order rotates each round. A response counts only with status 200 and
  the exact size.
