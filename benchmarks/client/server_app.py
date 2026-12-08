"""The origin the client benchmark talks to: one Stario app, one listener.

Started by ``bench.py`` as a subprocess, once without TLS and once with it
(``STARIO_SSL_CERTFILE`` / ``STARIO_SSL_KEYFILE``). The same port serves
HTTP/1.1 and HTTP/2: over TLS ALPN picks, and in cleartext the server sniffs
the HTTP/2 preface, so a client with prior knowledge speaks HTTP/2 to the
``http://`` listener with no setting on the server.

Routes (every response has a known size, so the harness can check it):

- ``GET /json``        a small JSON object
- ``GET /page``        an HTML page of exactly ``PAGE_SIZE`` bytes
- ``GET /events/{n}``  ``n`` server-sent events, then the stream ends
- ``GET /hold``        one event, then the stream stays open until the client leaves
- ``GET /ready``       readiness probe
"""

import asyncio

import stario.json as stario_json
from stario import App, Route, Span, serve

try:
    import orjson

    stario_json.set_codec(orjson.dumps, orjson.loads)
except ImportError:
    pass

PAGE_SIZE = 50 * 1024
_HEAD = b"<!doctype html><html><head><title>bench</title></head><body>\n"
_TAIL = b"</body></html>\n"
_ROW = b"<p class=row>The quick brown fox jumps over the lazy dog, again and again.</p>\n"
_body = _HEAD + _ROW * ((PAGE_SIZE - len(_HEAD) - len(_TAIL)) // len(_ROW))
PAGE = _body + b" " * (PAGE_SIZE - len(_body) - len(_TAIL)) + _TAIL
assert len(PAGE) == PAGE_SIZE

JSON_BODY = {"id": 42, "name": "stario", "tags": ["a", "b", "c"], "ok": True}
CHUNK = 100  # events written between two drains


def event(i: int) -> bytes:
    return b'data: {"i":%d,"text":"hello from the benchmark"}\n\n' % i


async def ready(c, w):
    w.text("ok")


async def json_endpoint(c, w):
    w.json(JSON_BODY)


async def page(c, w):
    w.html(PAGE)


async def events(c, w):
    n = int(c.match.params["n"])
    w.headers.set("content-type", "text/event-stream")
    w.headers.set("cache-control", "no-store")
    w.write_headers(200)
    for start in range(0, n, CHUNK):
        w.write(b"".join(event(i) for i in range(start, min(start + CHUNK, n))))
        await w.drain()
        if w.closing:
            return
    w.end()


async def hold(c, w):
    w.headers.set("content-type", "text/event-stream")
    w.headers.set("cache-control", "no-store")
    w.write_headers(200)
    w.write(event(0))
    async with c.alive():
        await asyncio.sleep(3600)


async def bootstrap(app: App, span: Span):
    app.add(Route("GET /ready"), ready)
    app.add(Route("GET /json"), json_endpoint)
    app.add(Route("GET /page"), page)
    app.add(Route("GET /events/{n}"), events)
    app.add(Route("GET /hold"), hold)
    yield


if __name__ == "__main__":
    try:
        import uvloop

        uvloop.run(serve(bootstrap))
    except ImportError:
        asyncio.run(serve(bootstrap))
