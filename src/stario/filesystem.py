"""A directory on disk, exposed at a URL prefix.

`Assets` fingerprints names (immutable, 307 from the logical path).
`Files` serves the live path (ETag, 304). Build at import. Call `href()`
there. Call `await attach(app)` in bootstrap (register + load).

    STATIC = Assets("./static", "/static")
    UPLOADS = Files("./uploads", "/data")
    css = STATIC.href("css/app.css")

    async def bootstrap(app, span):
        span.attrs(await STATIC.attach(app))
        await UPLOADS.attach(app)
        yield

The `Assets` directory must exist at construction.
"""

from __future__ import annotations

import asyncio
import errno
import functools
import os
import re
import stat as stat_module
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from os import stat_result
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, NamedTuple, TypeGuard

from stario.exceptions import StarioError, StarioRuntime
from stario.http.compression import (
    CompressionConfig,
    compress_bytes,
    content_type_is_compressible,
    negotiate_content_encoding,
)
from stario.http.headers import encode_header_value
from stario.http.route import Route, append_query_fragment, public_prefix
from stario_cython.codecs import xxh64

if TYPE_CHECKING:
    from stario.http.app import App
    from stario.http.context import Context
    from stario.http.headers import Headers, RequestHeaders
    from stario.http.writer import Writer

DEFAULT_TYPE: Final = b"application/octet-stream"
CONTENT_TYPES: Final = {
    ".html": b"text/html; charset=utf-8",
    ".htm": b"text/html; charset=utf-8",
    ".css": b"text/css; charset=utf-8",
    ".js": b"application/javascript; charset=utf-8",
    ".mjs": b"application/javascript; charset=utf-8",
    ".json": b"application/json; charset=utf-8",
    ".xml": b"application/xml; charset=utf-8",
    ".txt": b"text/plain; charset=utf-8",
    ".md": b"text/markdown; charset=utf-8",
    ".png": b"image/png",
    ".jpg": b"image/jpeg",
    ".jpeg": b"image/jpeg",
    ".gif": b"image/gif",
    ".svg": b"image/svg+xml; charset=utf-8",
    ".ico": b"image/x-icon",
    ".webp": b"image/webp",
    ".avif": b"image/avif",
    ".woff": b"font/woff",
    ".woff2": b"font/woff2",
    ".ttf": b"font/ttf",
    ".otf": b"font/otf",
    ".pdf": b"application/pdf",
    ".zip": b"application/zip",
    ".mp3": b"audio/mpeg",
    ".mp4": b"video/mp4",
    ".webm": b"video/webm",
    ".wasm": b"application/wasm",
}
# Precompressed variants a static file can be served as, best first: br wins
# ties because these bytes are encoded once at load, so only wire size counts.
CODECS: Final = (b"br", b"zstd", b"gzip")
WINDOWS: Final = sys.platform == "win32"
# EINVAL: Win32 refuses a name it cannot parse; that is a missing file too.
PATH_ERRNOS: Final = frozenset(
    (
        errno.EACCES,
        errno.ENOENT,
        errno.ENOTDIR,
        errno.ELOOP,
        errno.ENAMETOOLONG,
        *((errno.EINVAL,) if WINDOWS else ()),
    )
)
# No filesystem stores a longer name or path, so longer ones are a 404 without
# a syscall (Linux NAME_MAX and PATH_MAX; NTFS allows 255 UTF-16 units).
MAX_SEGMENT_CHARS: Final = 255
MAX_PATH_CHARS: Final = 4096
# An NTFS/FAT 8.3 alias such as `GIT~1` (for `.git`) or `REPORT~2.HTM`.
SHORT_NAME: Final = re.compile(r"[^.~]{0,6}~[0-9]{1,6}(?:\.[^.]{0,3})?")
# O_BINARY: without it Windows translates CRLF and stops reading at ^Z.
OPEN_FLAGS: Final = (
    os.O_RDONLY
    | getattr(os, "O_BINARY", 0)
    | getattr(os, "O_CLOEXEC", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    # A FIFO swapped in for a file would block open() until a writer came;
    # the S_ISREG check after the open rejects it. No effect on regular files.
    | getattr(os, "O_NONBLOCK", 0)
)
# Windows reparse tags with the name-surrogate bit redirect a path to another
# name, like a symlink (symlinks, junctions, WSL and container links); S_ISLNK
# is true only for symlinks. Cloud placeholders and AppExecLinks lack the bit.
IO_REPARSE_TAG_MOUNT_POINT: Final = 0xA0000003
REPARSE_TAG_NAME_SURROGATE: Final = 0x20000000
# Win32 rejects these in a name: `:` also selects a drive (`C:x`) or an NTFS
# stream (`a.txt::$DATA`).
WINDOWS_RESERVED_CHARS: Final = frozenset('<>:"|?*' + "".join(map(chr, range(32))))
# Names that open a device in every directory, with or without an extension.
WINDOWS_DEVICES: Final = frozenset(
    (
        "CON",
        "PRN",
        "AUX",
        "NUL",
        "CONIN$",
        "CONOUT$",
        *(
            f"{base}{n}"
            for base in ("COM", "LPT")
            for n in "123456789\u00b9\u00b2\u00b3"
        ),
    )
)
if hasattr(os, "pread"):
    _pread = os.pread
else:  # Windows has no os.pread; each fd here is exclusive to one response
    # (and `_read_span` never lets it close while a read is in flight).

    def _pread(fd: int, size: int, offset: int, /) -> bytes:
        os.lseek(fd, offset, os.SEEK_SET)
        return os.read(fd, size)


COMPRESSION: Final = CompressionConfig(
    min_size=256,
    zstd_level=9,
    zstd_window_log=21,
    brotli_level=9,
    brotli_window_log=22,
    gzip_level=7,
    gzip_window_bits=15,
)
HASH_CHUNK: Final = 4 << 20
STREAM_SPAN: Final = 1 << 20
# Media types that can execute or render active content in the browser.
_ACTIVE_TYPES: Final = frozenset(
    {
        b"text/html",
        b"application/xhtml+xml",
        b"image/svg+xml",
        b"text/xml",
        b"application/xml",
        b"text/javascript",
        b"application/javascript",
        b"application/ecmascript",
    }
)
# `untrusted` serves these as application/octet-stream. A browser ignores
# `content-disposition` and the sandbox CSP when a page loads the URL as a
# script, service worker, or stylesheet; with nosniff, the media type is what
# stops it.
_UNTRUSTED_REWRITE: Final = _ACTIVE_TYPES | {
    b"text/css",
    b"application/wasm",
    # Every other JavaScript MIME type essence a browser runs (WHATWG
    # mimesniff), for a `content_types` table that names one of them.
    b"application/x-ecmascript",
    b"application/x-javascript",
    b"text/ecmascript",
    b"text/javascript1.0",
    b"text/javascript1.1",
    b"text/javascript1.2",
    b"text/javascript1.3",
    b"text/javascript1.4",
    b"text/javascript1.5",
    b"text/jscript",
    b"text/livescript",
    b"text/x-ecmascript",
    b"text/x-javascript",
}


class _Unsat:
    __slots__ = ()


UNSAT: Final = _Unsat()


class _Range(NamedTuple):
    start: int
    end: int


@dataclass(slots=True, frozen=True)
class _Hashed:
    hashed_path: str
    url: str
    source: Path
    size: int
    modified_ns: int
    digest: str


@dataclass(slots=True, frozen=True)
class _Cached:
    """Held body. `identity` is live-only. Empty `encodings` means identity only."""

    content_type: bytes
    content: bytes
    identity: tuple[int, int, int, int] | None = None
    encodings: dict[bytes, bytes] = field(default_factory=dict[bytes, bytes])


class _Ready:
    """An `Assets` file held in memory, with every response header it needs.

    Built once at load: a GET without `Range` sends these bytes as they are.
    """

    __slots__ = (
        "cache_control",
        "cached",
        "content_lengths",
        "content_type",
        "etags",
        "hashed",
        "last_modified",
        "modified",
        "vary",
    )

    def __init__(self, hashed: _Hashed, cached: _Cached, cache_control: bytes) -> None:
        self.hashed = hashed
        self.cached = cached
        self.cache_control = cache_control
        self.content_type = cached.content_type
        self.modified = hashed.modified_ns / 1_000_000_000
        self.last_modified = _http_date(int(self.modified))
        self.vary = tuple(cached.encodings)
        self.etags: dict[bytes | None, bytes] = {None: _etag(hashed.digest, None)}
        self.content_lengths: dict[bytes | None, bytes] = {
            None: b"%d" % len(cached.content)
        }
        for encoding, data in cached.encodings.items():
            self.etags[encoding] = _etag(hashed.digest, encoding)
            self.content_lengths[encoding] = b"%d" % len(data)


@functools.lru_cache(maxsize=256)
def _negotiate_cached(accept: bytes, available: tuple[bytes, ...]) -> bytes | None:
    return negotiate_content_encoding(accept, available, CODECS)


def _negotiate(accept: bytes, available: tuple[bytes, ...]) -> bytes | None:
    """`negotiate_content_encoding` over `CODECS`; few distinct headers repeat."""
    if not accept:
        return None
    if len(accept) > 512:
        return negotiate_content_encoding(accept, available, CODECS)
    return _negotiate_cached(accept, available)


def _identity(stat: stat_result) -> tuple[int, int, int, int]:
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)


def _is_relative(path: object) -> TypeGuard[str]:
    if (
        type(path) is not str
        or not path
        or len(path) > MAX_PATH_CHARS
        or "\0" in path
        or "\\" in path
        or path.startswith("/")
    ):
        return False
    parts = path.split("/")
    if any(part in {"", ".", ".."} or len(part) > MAX_SEGMENT_CHARS for part in parts):
        return False
    return not (WINDOWS and any(map(_windows_unsafe, parts)))


def _windows_unsafe(part: str) -> bool:
    """True for a segment Win32 would not open as the name it spells.

    Besides reserved characters and device names, Win32 strips trailing dots
    and spaces, so `app.py.` would open `app.py`.
    """
    if part[-1] in ". " or not WINDOWS_RESERVED_CHARS.isdisjoint(part):
        return True
    return part.split(".", 1)[0].rstrip(" ").upper() in WINDOWS_DEVICES


def _is_link(file_stat: stat_result) -> bool:
    """A symlink, or (Windows) a junction or other name-surrogate reparse point."""
    return stat_module.S_ISLNK(file_stat.st_mode) or bool(
        getattr(file_stat, "st_reparse_tag", 0) & REPARSE_TAG_NAME_SURROGATE
    )


def _short_name_alias(directory: Path, path: str) -> bool:
    """True when a segment of `path` names a file only through an 8.3 alias.

    NTFS and FAT also answer to short names (`GIT~1` for `.git`), and a Linux
    or macOS host serving such a volume (ntfs-3g, vfat, an SMB share, WSL's
    `/mnt/c`) resolves them too; realpath() there never expands them. A
    segment shaped like one must appear verbatim in its directory listing.
    Windows expands aliases in resolve(), and `Files` checks that path instead.
    """
    if "~" not in path:
        return False
    current = directory
    for part in path.split("/"):
        following = current / part
        if SHORT_NAME.fullmatch(part):
            # List the directory only for a name that exists: a miss is a 404
            # either way, and a request must not buy a listing of a large
            # directory with a made-up `x~1`.
            try:
                os.lstat(following)
            except OSError:
                return False
            try:
                if part not in os.listdir(current):
                    return True
            except OSError:
                return True
        current = following
    return False


def _opened_path(fd: int) -> str | None:
    """The path the OS reports for an open fd, or None where it cannot say."""
    if WINDOWS:
        return _windows_final_path(fd)
    if sys.platform == "darwin":
        import fcntl

        try:
            raw = fcntl.fcntl(fd, getattr(fcntl, "F_GETPATH", 50), bytes(1024))
        except OSError:
            return None
        return os.fsdecode(raw.split(b"\0", 1)[0])
    try:
        return os.readlink(f"/proc/self/fd/{fd}")
    except OSError:  # no /proc (a minimal container, a BSD)
        return None


@functools.cache
def _final_path_api() -> Any:
    """kernel32.GetFinalPathNameByHandleW with its signature set; None if absent."""
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32")  # pyrefly: ignore[missing-attribute]
        api = kernel32.GetFinalPathNameByHandleW
    except ImportError, AttributeError, OSError:
        return None
    api.argtypes = (wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD)
    api.restype = wintypes.DWORD
    return api


def _windows_final_path(fd: int) -> str | None:
    """The normalized DOS path of an open fd; None when Windows cannot say."""
    api = _final_path_api()
    if api is None:
        return None
    try:
        import ctypes
        import msvcrt

        handle = msvcrt.get_osfhandle(fd)  # pyrefly: ignore[missing-attribute]
    except ImportError, OSError:
        return None
    size = 1024
    while True:
        buffer = ctypes.create_unicode_buffer(size)
        length = api(handle, buffer, size, 0)  # FILE_NAME_NORMALIZED | VOLUME_NAME_DOS
        if not length:
            return None
        if length < size:
            return buffer.value
        size = length + 1  # too small: `length` is the size it needs


def _same_path(opened: str, vetted: str) -> bool:
    """Compare paths the way the platform's filesystems compare names."""
    if WINDOWS:
        return _strip_win_prefix(opened).lower() == _strip_win_prefix(vetted).lower()
    if sys.platform == "darwin":  # APFS/HFS+: case- and normalization-insensitive
        return _fold(opened) == _fold(vetted)
    return opened == vetted


def _strip_win_prefix(path: str) -> str:
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    if path.startswith("\\\\?\\"):
        return path[4:]
    return path


def _fold(path: str) -> str:
    import unicodedata

    return unicodedata.normalize("NFC", path).casefold()


def _opened_is_vetted(
    fd: int, file_stat: stat_result, source: Path, vetted: stat_result
) -> bool:
    """True when the open fd is the file resolve() vetted at `source`.

    The OS's own path for the fd (Linux /proc, macOS F_GETPATH, Windows
    GetFinalPathNameByHandleW) changes if a link was swapped into any
    component between resolve() and the open. Where the OS cannot say, the
    device and inode resolve() saw stand in, which a swap of the last
    component still changes.
    """
    opened = _opened_path(fd)
    if opened is not None:
        return _same_path(opened, os.fspath(source))
    return (file_stat.st_dev, file_stat.st_ino) == (vetted.st_dev, vetted.st_ino)


def _is_hidden(path: str) -> bool:
    return any(part.startswith(".") for part in path.split("/"))


def _bad_path(path: object) -> StarioError:
    return StarioError(
        "File path must be a non-empty relative POSIX path",
        context={"path": path},
        help_text="Use a path like 'css/app.css'. Do not use '..', a leading slash, or backslashes.",
        example='files.href("css/app.css")',
    )


def _hidden(path: str) -> StarioError:
    return StarioError(
        "Hidden path segments are not served",
        context={"path": path},
        help_text="Pass include_hidden=True to serve names that start with a dot.",
        example="Files(directory, include_hidden=True)",
    )


def _missing(path: str | Path) -> StarioError:
    return StarioError(
        "File not found",
        context={"path": str(path)},
        help_text="The path must name a regular file inside the directory.",
        example='root.href("css/app.css")',
    )


def _changed(path: str | Path) -> StarioRuntime:
    return StarioRuntime(
        "File changed while hashing",
        context={"path": str(path)},
        help_text=(
            "Finish writing the file before href() or load(). "
            "Restart after an Assets file changes."
        ),
    )


def _header(value: str | bytes, *, field: str) -> bytes:
    try:
        text = value.decode("latin-1") if isinstance(value, bytes) else value
        return encode_header_value(text)
    except (UnicodeDecodeError, UnicodeEncodeError, ValueError) as exc:
        raise StarioError(
            "Header value must be text or bytes without control characters",
            context={"field": field},
            help_text="Pass a str or latin-1 bytes with no CR, LF, or NUL.",
        ) from exc


def _fingerprint(path: Path) -> str:
    hasher = xxh64()
    with path.open("rb") as handle:
        while chunk := handle.read(HASH_CHUNK):
            hasher.update(chunk)
    return hasher.hexdigest()


def _open_regular(path: Path | str) -> tuple[int, stat_result] | None:
    """Open a regular file without following a final symlink. Caller closes the fd."""
    try:
        fd = os.open(path, OPEN_FLAGS)
    except OSError as exc:
        if exc.errno in PATH_ERRNOS:
            return None
        raise
    try:
        file_stat = os.fstat(fd)
        if not stat_module.S_ISREG(file_stat.st_mode):
            os.close(fd)
            return None
        if hasattr(os, "O_NONBLOCK"):
            # Only the open needed it; reads go back to blocking.
            os.set_blocking(fd, True)
    except BaseException:
        os.close(fd)
        raise
    return fd, file_stat


def _close_unclaimed(future: asyncio.Future[Any]) -> None:
    """Close the fd a worker thread opened after its awaiting task was cancelled."""
    try:
        opened = future.result()
    except BaseException:
        return
    if opened is not None:
        os.close(opened[0])


async def _to_thread_open[P](
    open_in_thread: Callable[[P], tuple[Any, ...] | None], arg: P
) -> tuple[Any, ...] | None:
    """Resolve/open in a worker thread; a cancelled waiter still frees the fd."""
    loop = asyncio.get_running_loop()
    future = loop.run_in_executor(None, open_in_thread, arg)
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        future.add_done_callback(_close_unclaimed)
        raise


def _parse_range(header: bytes, size: int) -> _Range | _Unsat | None:
    """Inclusive start/end, `UNSAT`, or `None` when Range is absent or ignored."""
    if not header:
        return None
    unit, sep, spec = header.partition(b"=")
    spec = spec.strip()
    if sep != b"=" or unit.strip().lower() != b"bytes":
        return None
    if b"," in spec:
        # Several ranges: ignore the header and send the full body (RFC 9110 14.2).
        return None
    if b"-" not in spec or size <= 0:
        return UNSAT
    start_text, _, end_text = spec.partition(b"-")
    try:
        if not start_text:
            length = int(end_text)
            return _Range(max(size - length, 0), size - 1) if length > 0 else UNSAT
        start = int(start_text)
        if start < 0 or start >= size:
            return UNSAT
        end = int(end_text) if end_text else size - 1
    except ValueError:
        return UNSAT
    return UNSAT if end < start else _Range(start, min(end, size - 1))


def _etag_matches(value: bytes, etag: bytes) -> bool:
    current = etag.removeprefix(b"W/")
    return any(
        item.strip() == b"*" or item.strip().removeprefix(b"W/") == current
        for item in value.split(b",")
    )


def _etag(base: str, encoding: bytes | None) -> bytes:
    """Strong validator, distinct per content-coding (RFC 9110 §8.8.1)."""
    if encoding is None:
        return f'"{base}"'.encode()
    return f'"{base}-{encoding.decode()}"'.encode()


def _stat_validator(stat: stat_result) -> str:
    return f"{stat.st_dev:x}-{stat.st_ino:x}-{stat.st_mtime_ns:x}-{stat.st_size:x}"


_HTTP_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_HTTP_MONTHS = (
    "",
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)


@functools.lru_cache(maxsize=1024)
def _http_date(seconds: int) -> bytes:
    tm = time.gmtime(seconds)
    return (
        f"{_HTTP_DAYS[tm.tm_wday]}, {tm.tm_mday:02d} {_HTTP_MONTHS[tm.tm_mon]} "
        f"{tm.tm_year:04d} {tm.tm_hour:02d}:{tm.tm_min:02d}:{tm.tm_sec:02d} GMT"
    ).encode("ascii")


def _range_header(
    request: RequestHeaders, identity_etag: bytes, modified: float
) -> bytes:
    range_header = request.unsafe_get(b"range", b"")
    if not range_header:
        return b""
    if (if_range := request.unsafe_get(b"if-range")) is None:
        return range_header
    stripped = if_range.strip()
    if stripped.startswith(b"W/"):
        return b""
    if stripped.startswith(b'"'):
        return range_header if stripped == identity_etag else b""
    return range_header if _date_matches(stripped, modified) else b""


def _fresh(request: RequestHeaders, etag: bytes, modified: float) -> bool:
    if_none_match = request.unsafe_get(b"if-none-match")
    if if_none_match is None:
        since = request.unsafe_get(b"if-modified-since")
        return since is not None and _date_matches(since, modified)
    return _etag_matches(if_none_match, etag)


def _not_found(writer: Writer) -> None:
    writer.headers.unsafe_set(b"x-content-type-options", b"nosniff")
    writer.text("Not Found", 404)


def _date_matches(value: bytes, modified: float) -> bool:
    from datetime import UTC
    from email.utils import parsedate_to_datetime

    try:
        parsed = parsedate_to_datetime(value.decode("ascii"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return int(modified) <= int(parsed.timestamp())
    except UnicodeDecodeError, OverflowError, TypeError, ValueError:
        return False


def _empty_stats() -> dict[str, int]:
    return {
        "files": 0,
        "cached_files": 0,
        "streamed_files": 0,
        "budget_skipped_files": 0,
        "retained_bytes": 0,
        "compressed_files": 0,
    }


def _tally(stats: dict[str, int], entry: _Cached) -> None:
    stats["cached_files"] += 1
    stats["retained_bytes"] += len(entry.content) + sum(
        len(data) for data in entry.encodings.values()
    )
    if entry.encodings:
        stats["compressed_files"] += 1


async def _read_span(fd: int, size: int, offset: int) -> bytes:
    """One `_pread` in a worker thread that never outlives its caller.

    The caller closes `fd` once this returns or raises. A read left running
    after a cancel (a client reset) would race that close: on Windows the
    close blocks the event loop on the CRT's fd lock, and the reused fd
    number could hand the lseek/read fallback another response's file.
    """
    read = asyncio.ensure_future(asyncio.to_thread(_pread, fd, size, offset))
    try:
        return await asyncio.shield(read)
    except asyncio.CancelledError:
        while not read.done():
            try:
                await asyncio.wait((read,))
            except asyncio.CancelledError:
                continue
        raise


async def _stream(writer: Writer, fd: int, start: int, length: int) -> None:
    """Send `length` bytes from `start` in an already-open fd. Caller closes it.

    Regular files have no asyncio readiness API (`epoll` reports them ready).
    Each span is one `os.pread` in a worker thread.
    """
    offset = start
    remaining = length
    while remaining:
        if writer.disconnected:
            return
        chunk = await _read_span(fd, min(STREAM_SPAN, remaining), offset)
        if not chunk:
            break
        offset += len(chunk)
        remaining -= len(chunk)
        if writer.disconnected:
            return
        writer.write(chunk)
        # Bound memory for slow clients: do not read ahead of the socket.
        await writer.drain()
    if remaining > 0:
        # File shrank while streaming; Content-Length is already on the wire,
        # so do not finish the response with fewer bytes than promised.
        writer.abort()
        return
    writer.end()


def _set_file_headers(
    headers: Headers,
    cache_control: bytes,
    content_type: bytes,
    etag: bytes,
    last_modified: bytes,
    vary: bool,
) -> None:
    """The headers every file answer carries (200, 206, 304 and 416)."""
    headers.unsafe_set(b"cache-control", cache_control)
    headers.unsafe_set(b"content-type", content_type)
    headers.unsafe_set(b"x-content-type-options", b"nosniff")
    headers.unsafe_set(b"etag", etag)
    headers.unsafe_set(b"last-modified", last_modified)
    headers.unsafe_set(b"accept-ranges", b"bytes")
    if vary:
        headers.unsafe_merge_vary(b"accept-encoding")


def _emit_cached(writer: Writer, cached: _Cached, encoding: bytes | None) -> None:
    """A 200 with a held body, or its precompressed `encoding` variant."""
    headers = writer.headers
    if encoding is None:
        body = cached.content
    else:
        body = cached.encodings[encoding]
        headers.unsafe_set(b"content-encoding", encoding)
    headers.unsafe_set(b"content-length", b"%d" % len(body))
    writer.write_headers(200).end(body)


def _emit_ready(request: RequestHeaders, writer: Writer, ready: _Ready) -> None:
    """`_Mount._serve` for a held `Assets` file and a request without `Range`.

    The ETags and `Last-Modified` were built at load; the headers and the
    body go out through the same two functions `_serve` uses.
    """
    encoding = (
        _negotiate(request.unsafe_get(b"accept-encoding", b""), ready.vary)
        if ready.vary
        else None
    )
    etag = ready.etags[encoding]
    headers = writer.headers
    _set_file_headers(
        headers,
        ready.cache_control,
        ready.content_type,
        etag,
        ready.last_modified,
        bool(ready.vary),
    )
    if _fresh(request, etag, ready.modified):
        writer.write_headers(304).end()
        return
    if encoding is None:
        body = ready.cached.content
    else:
        body = ready.cached.encodings[encoding]
        headers.unsafe_set(b"content-encoding", encoding)
    headers.unsafe_set(b"content-length", ready.content_lengths[encoding])
    writer.write_headers(200).end(body)


class _Mount:
    """Directory, prefix, and the shared register / load / read path."""

    _pin_root = False
    _default_prefix = "/data"
    _default_cache_control = "private, no-cache"
    _default_codecs: tuple[str, ...] = ()

    __slots__ = (
        "_cache",
        "_cache_control",
        "_codecs",
        "_compression",
        "_content_types",
        "_loaded",
        "_root",
        "_route",
        "directory",
        "follow_symlinks",
        "include_hidden",
        "max_bytes",
        "max_file_size",
        "prefix",
        "stats",
    )

    stats: dict[str, int]

    def __init__(
        self,
        directory: Path | str,
        url_prefix: str | None = None,
        *,
        include_hidden: bool = False,
        follow_symlinks: bool = False,
        content_types: Mapping[str, str | bytes] | None = None,
    ) -> None:
        kind = type(self).__name__
        if any(type(flag) is not bool for flag in (include_hidden, follow_symlinks)):
            raise StarioError(
                "include_hidden and follow_symlinks must be bool",
                help_text="Pass True or False, not 1 or 0.",
            )
        self.directory = (
            Path(directory).resolve() if self._pin_root else Path(directory).absolute()
        )
        if self._pin_root and not self.directory.is_dir():
            raise StarioError(
                f"{kind} directory not found: {self.directory}",
                context={"path": str(self.directory)},
                help_text=f"Create the directory before {kind}(...).",
            )
        if url_prefix is not None and type(url_prefix) is not str:
            raise StarioError(
                "URL prefix must be a string",
                context={"url_prefix": url_prefix},
                help_text='Use "/static" or "//cdn.example.com/static".',
            )
        prefix = self._default_prefix if url_prefix is None else url_prefix
        self.prefix = public_prefix(prefix)
        self._route = Route(
            "GET",
            "/{path...}" if self.prefix == "/" else f"{self.prefix}/{{path...}}",
        )
        self.include_hidden = include_hidden
        self.follow_symlinks = follow_symlinks
        types = dict(CONTENT_TYPES)
        if content_types is not None:
            for suffix, content_type in content_types.items():
                if type(suffix) is not str or not suffix.startswith("."):
                    raise StarioError(
                        "content type keys must be file suffixes",
                        context={"key": suffix},
                        help_text='Use keys like ".css" or ".webmanifest".',
                    )
                types[suffix.lower()] = _header(
                    content_type, field=f"content_types[{suffix!r}]"
                )
        self._content_types = types
        self._cache: dict[str, _Cached] = {}
        self._cache_control: bytes = b""
        self._codecs: tuple[bytes, ...] = ()
        self._compression: CompressionConfig = COMPRESSION
        self.max_bytes = 0
        self.max_file_size = 0
        self.stats: dict[str, int] = _empty_stats()
        self._loaded = False
        # The real path of `directory`, resolved on first use (see resolve()).
        self._root: Path | None = None

    def register(
        self,
        app: App,
        *,
        cache_control: str | None = None,
    ) -> None:
        """Attach the GET route (it answers HEAD too). Prefer `attach()` in bootstrap."""
        kind = type(self).__name__
        if self.prefix.startswith("//"):
            raise StarioError(
                f"{kind} can only serve an app-relative prefix",
                context={"url_prefix": self.prefix},
                help_text="Use a host prefix on href() only. attach() needs /static or /data.",
            )
        if not self.directory.is_dir():
            raise StarioError(
                f"{kind} directory not found: {self.directory}",
                context={"path": str(self.directory)},
                help_text="Create the directory before attach().",
            )
        self._cache_control = _header(
            self._default_cache_control if cache_control is None else cache_control,
            field="cache_control",
        )
        app.add(self._route, self)

    async def load(
        self,
        *,
        max_bytes: int = 64 << 20,
        max_file_size: int = 1 << 20,
        precompress: Iterable[str] | None = None,
        compression: CompressionConfig = COMPRESSION,
    ) -> Mapping[str, int]:
        """Walk the directory, hold small files, and compress them. `Assets` also hashes the rest.

        Stats: `files`, `cached_files`, `streamed_files`, `budget_skipped_files`,
        `retained_bytes`, `compressed_files`.
        """
        kind = type(self).__name__
        if self._loaded:
            raise StarioRuntime(
                f"{kind} is already loaded",
                help_text=f"You can only load a {kind} object once.",
            )
        if not self.directory.is_dir():
            raise StarioError(
                f"{kind} directory not found: {self.directory}",
                context={"path": str(self.directory)},
                help_text="Create the directory before load().",
            )
        if type(compression) is not CompressionConfig or compression.min_size < 0:
            raise StarioError(
                "compression must be a CompressionConfig with min_size >= 0",
                help_text="Pass CompressionConfig(...) or omit compression=.",
            )
        for name, value in (
            ("max_bytes", max_bytes),
            ("max_file_size", max_file_size),
        ):
            if type(value) is not int or value <= 0:
                raise StarioError(
                    f"{name} must be a positive integer",
                    help_text="Pass a byte count greater than zero.",
                )
        if isinstance(precompress, str | bytes):
            raise StarioError(
                "precompress must be an iterable of codec names",
                help_text='Pass ("br", "zstd", "gzip") or a subset. Do not pass a string.',
                example='await files.load(precompress=("br", "gzip"))',
            )
        source = self._default_codecs if precompress is None else precompress
        try:
            names = set(source)
        except TypeError as exc:
            raise StarioError(
                "precompress must be an iterable of codec names",
                help_text='Pass ("br", "zstd", "gzip") or a subset. Do not pass a string.',
                example='await files.load(precompress=("br", "gzip"))',
            ) from exc
        if bad := [
            name
            for name in names
            if type(name) is not str or name.encode() not in CODECS
        ]:
            raise StarioError(
                "precompress contains unsupported codecs",
                context={"unsupported": bad},
                help_text="Supported codecs are br, zstd, and gzip.",
            )
        wanted = {name.encode() for name in names}
        enabled = compression.enabled_encodings()
        if disabled := [name for name in names if name.encode() not in enabled]:
            raise StarioError(
                "precompress selects disabled codecs",
                context={"disabled": disabled},
                help_text="Enable the codec on CompressionConfig or omit it from precompress.",
            )
        self.max_bytes = max_bytes
        self.max_file_size = max_file_size
        self._compression = compression
        self._codecs = tuple(token for token in CODECS if token in wanted)
        await asyncio.to_thread(self._load)
        self._loaded = True
        return self.stats

    async def attach(
        self,
        app: App,
        *,
        cache_control: str | None = None,
        max_bytes: int = 64 << 20,
        max_file_size: int = 1 << 20,
        precompress: Iterable[str] | None = None,
        compression: CompressionConfig = COMPRESSION,
    ) -> Mapping[str, int]:
        """Register GET (and so HEAD), then load the tree. Returns the stats of `load()`."""
        self.register(app, cache_control=cache_control)
        if self._loaded:
            return self.stats
        return await self.load(
            max_bytes=max_bytes,
            max_file_size=max_file_size,
            precompress=precompress,
            compression=compression,
        )

    def _load(self) -> None:
        raise NotImplementedError

    def resolve(self, path: str) -> tuple[Path, stat_result] | None:
        if not _is_relative(path):
            return None
        if not self.include_hidden and _is_hidden(path):
            return None
        if (
            not self.include_hidden
            and not WINDOWS
            and _short_name_alias(self.directory, path)
        ):
            return None
        parts = Path(*path.split("/"))
        try:
            if not self.follow_symlinks:
                current = self.directory
                for part in parts.parts:
                    current /= part
                    if _is_link(current.lstat()):
                        return None
            resolved = self.directory.joinpath(parts).resolve(strict=True)
            root = self._root
            if root is None or not resolved.is_relative_to(root):
                # First use, or `directory` now points elsewhere (a re-pointed
                # symlink): resolve the root again, once, not on every request.
                root = self._root = self.directory.resolve(strict=True)
                if not resolved.is_relative_to(root):
                    return None
            if (
                (WINDOWS or self.follow_symlinks)
                and not self.include_hidden
                and _is_hidden(resolved.relative_to(root).as_posix())
            ):
                # An 8.3 short name (`GIT~1` for `.git`) has no leading dot;
                # resolve() expands it to the long name. A followed symlink
                # can name a dotfile the same way.
                return None
            file_stat = resolved.stat()
        except FileNotFoundError:
            return None
        except ValueError:  # a name the OS cannot represent
            return None
        except OSError as exc:
            if exc.errno in PATH_ERRNOS:
                return None
            raise
        if not stat_module.S_ISREG(file_stat.st_mode):
            return None
        return resolved, file_stat

    def _walk(self) -> list[tuple[str, Path, stat_result]]:
        root = self.directory
        resolved_root = root if self._pin_root else root.resolve(strict=True)
        root_stat = resolved_root.stat()
        visited = {(root_stat.st_dev, root_stat.st_ino)}
        stack = [(os.fspath(root), "")]
        found: list[tuple[str, Path, stat_result]] = []
        follow = self.follow_symlinks
        while stack:
            current, prefix = stack.pop()
            try:
                with os.scandir(current) as entries:
                    for entry in entries:
                        name = entry.name
                        if not self.include_hidden and name.startswith("."):
                            continue
                        relative = f"{prefix}/{name}" if prefix else name
                        if not follow and (
                            entry.is_symlink()
                            # Junctions and other name surrogates; cached by scandir.
                            or (WINDOWS and _is_link(entry.stat(follow_symlinks=False)))
                        ):
                            continue
                        try:
                            if WINDOWS:
                                # DirEntry.stat() leaves st_ino and st_dev 0
                                # there: no identity, and every directory
                                # would look visited.
                                file_stat = os.stat(entry.path, follow_symlinks=follow)
                            else:
                                file_stat = entry.stat(follow_symlinks=follow)
                            path = Path(entry.path)
                            if follow:
                                path = path.resolve(strict=True)
                                if not path.is_relative_to(resolved_root):
                                    continue
                        except OSError as exc:
                            if exc.errno in PATH_ERRNOS:
                                continue
                            raise
                        if stat_module.S_ISDIR(file_stat.st_mode):
                            key = (file_stat.st_dev, file_stat.st_ino)
                            if key not in visited:
                                visited.add(key)
                                stack.append((entry.path, relative))
                        elif stat_module.S_ISREG(file_stat.st_mode):
                            found.append((relative, path, file_stat))
            except OSError as exc:
                if exc.errno not in PATH_ERRNOS:
                    raise
        found.sort(key=lambda item: item[0])
        return found

    def _hold(
        self,
        path: Path,
        content: bytes,
        budget: int,
        identity: tuple[int, int, int, int] | None = None,
    ) -> _Cached:
        """Entry for `content` plus the precompressed variants that fit `budget`."""
        content_type = self._content_types.get(path.suffix.lower(), DEFAULT_TYPE)
        encodings: dict[bytes, bytes] = {}
        retained = len(content)
        if (
            self._codecs
            and retained >= self._compression.min_size
            and content_type_is_compressible(content_type)
        ):
            for codec in self._codecs:
                compressed = compress_bytes(self._compression, codec, content)
                if len(compressed) >= len(content):
                    continue
                if retained + len(compressed) > budget:
                    continue
                encodings[codec] = compressed
                retained += len(compressed)
        return _Cached(content_type, content, identity, encodings)

    async def _emit_file(
        self, context: Context, writer: Writer, fd: int, size: int
    ) -> None:
        writer.headers.unsafe_set(b"content-length", b"%d" % size)
        if context.req.method == "HEAD":
            writer.write_headers(200).end()
            return
        writer.write_headers(200)
        await _stream(writer, fd, 0, size)

    async def __call__(self, context: Context, writer: Writer) -> None:
        raise NotImplementedError

    async def _serve(
        self,
        context: Context,
        writer: Writer,
        *,
        validator: str,
        size: int,
        modified: float,
        source: Path,
        cached: _Cached | None,
        fd: int | None = None,
        untrusted: bool = False,
    ) -> None:
        """Answer GET/HEAD for one file: validators, then 304, 416, 206, or 200.

        `validator` is the ETag base (digest or stat identity). `cached` holds
        the body and its precompressed variants; without it `fd` is streamed.
        """
        request = context.req.headers
        identity_etag = _etag(validator, None)
        byte_range = _parse_range(_range_header(request, identity_etag, modified), size)
        encodings = None if cached is None else cached.encodings
        # Range is always identity bytes, so negotiate encoding only for a full reply.
        encoding = (
            None
            if byte_range is not None or not encodings
            else _negotiate(
                request.unsafe_get(b"accept-encoding", b""), tuple(encodings)
            )
        )
        etag = identity_etag if encoding is None else _etag(validator, encoding)
        content_type = (
            cached.content_type
            if cached is not None
            else self._content_types.get(source.suffix.lower(), DEFAULT_TYPE)
        )
        active = False
        if untrusted:
            media_type = content_type.split(b";", 1)[0].strip().lower()
            active = media_type in _ACTIVE_TYPES
            if media_type in _UNTRUSTED_REWRITE:
                content_type = DEFAULT_TYPE
        _set_file_headers(
            writer.headers,
            self._cache_control,
            content_type,
            etag,
            _http_date(int(modified)),
            bool(encodings),
        )
        if untrusted:
            headers = writer.headers
            headers.unsafe_set(b"content-security-policy", b"sandbox")
            if active:
                headers.unsafe_set(b"content-disposition", b"attachment")
        if _fresh(request, etag, modified):
            writer.write_headers(304).end()
            return
        if byte_range is not None:
            await self._write_range(
                context,
                writer,
                byte_range,
                size=size,
                body=None if cached is None else cached.content,
                source=fd,
            )
            return
        if cached is not None:
            _emit_cached(writer, cached, encoding)
            return
        assert fd is not None
        await self._emit_file(context, writer, fd, size)

    async def _write_range(
        self,
        context: Context,
        writer: Writer,
        byte_range: _Range | _Unsat,
        *,
        size: int,
        source: int | None = None,
        body: bytes | None = None,
    ) -> None:
        headers = writer.headers
        if byte_range is UNSAT:
            headers.unsafe_set(b"content-range", b"bytes */%d" % size)
            headers.unsafe_set(b"content-length", b"0")
            writer.write_headers(416).end()
            return
        if not isinstance(byte_range, _Range):
            return
        start, end = byte_range
        headers.unsafe_set(b"content-range", b"bytes %d-%d/%d" % (start, end, size))
        headers.unsafe_set(b"content-length", b"%d" % (end - start + 1))
        if context.req.method == "HEAD":
            writer.write_headers(206).end()
            return
        if body is not None:
            writer.write_headers(206).end(body[start : end + 1])
            return
        assert source is not None
        writer.write_headers(206)
        await _stream(writer, source, start, end - start + 1)


class Assets(_Mount):
    """Fingerprinted files. `href()` hashes and pins. GET uses the hashed URL."""

    _pin_root = True
    _default_prefix = "/static"
    _default_cache_control = "public, max-age=31536000, immutable"
    _default_codecs = ("br", "zstd", "gzip")
    __slots__ = ("_catalog", "_hashed", "_ready")

    def __init__(
        self,
        directory: Path | str,
        url_prefix: str | None = None,
        *,
        include_hidden: bool = False,
        follow_symlinks: bool = False,
        content_types: Mapping[str, str | bytes] | None = None,
    ) -> None:
        super().__init__(
            directory,
            url_prefix,
            include_hidden=include_hidden,
            follow_symlinks=follow_symlinks,
            content_types=content_types,
        )
        self._catalog: dict[str, _Hashed] = {}
        self._hashed: dict[str, _Hashed] = {}
        # hashed path -> held file and its headers; filled by register + load.
        self._ready: dict[str, _Ready] = {}

    def href(
        self,
        path: str,
        /,
        *,
        query: Mapping[str, object] | None = None,
        fragment: str | None = None,
    ) -> str:
        if not _is_relative(path):
            raise _bad_path(path)
        return append_query_fragment(
            self._hash(path).url, query=query, fragment=fragment
        )

    def _hash(self, logical: str) -> _Hashed:
        if logical in self._catalog:
            return self._catalog[logical]
        resolved = self.resolve(logical)
        if resolved is None:
            raise _missing(logical)
        path, file_stat = resolved
        try:
            digest = _fingerprint(path)
            after = path.stat()
        except FileNotFoundError as exc:
            raise _changed(logical) from exc
        if (after.st_size, after.st_mtime_ns) != (
            file_stat.st_size,
            file_stat.st_mtime_ns,
        ):
            raise _changed(logical)
        return self._pin(logical, path, digest, after.st_size, after.st_mtime_ns)

    def _pin(
        self, logical: str, path: Path, digest: str, size: int, modified_ns: int
    ) -> _Hashed:
        parent, slash, name = logical.rpartition("/")
        stem, dot, extension = name.rpartition(".")
        hashed = f"{stem}.{digest}.{extension}" if dot and stem else f"{name}.{digest}"
        hashed_path = f"{parent}/{hashed}" if slash else hashed
        self._catalog[logical] = entry = _Hashed(
            hashed_path,
            self._route.href(hashed_path),
            path,
            size,
            modified_ns,
            digest,
        )
        self._hashed[hashed_path] = entry
        return entry

    def _load(self) -> None:
        stats = _empty_stats()
        # Entries `href()` pinned before load come first (budget priority)
        # and are verified against the disk. Each file is read once: held
        # while it fits `max_bytes`, only fingerprinted after that.
        pending: list[tuple[str, Path, int, int, _Hashed | None]] = [
            (logical, entry.source, entry.size, entry.modified_ns, entry)
            for logical, entry in self._catalog.items()
        ]
        pending += [
            (relative, path, file_stat.st_size, file_stat.st_mtime_ns, None)
            for relative, path, file_stat in self._walk()
            if relative not in self._catalog
        ]
        for logical, path, size, modified_ns, entry in pending:
            budget = self.max_bytes - stats["retained_bytes"]
            try:
                if size <= self.max_file_size and size <= budget:
                    content = path.read_bytes()
                    digest = xxh64(content).hexdigest()
                else:
                    content = None
                    digest = _fingerprint(path)
                after = path.stat()
            except FileNotFoundError as exc:
                raise _changed(logical) from exc
            if (after.st_size, after.st_mtime_ns) != (size, modified_ns) or (
                entry is not None and digest != entry.digest
            ):
                raise _changed(logical)
            if entry is None:
                entry = self._pin(logical, path, digest, size, modified_ns)
            if content is None:
                if size <= self.max_file_size:
                    stats["budget_skipped_files"] += 1
                continue
            loaded = self._hold(path, content, budget)
            self._cache[entry.hashed_path] = loaded
            _tally(stats, loaded)
        stats["files"] = len(self._catalog)
        stats["streamed_files"] = stats["files"] - stats["cached_files"]
        self.stats = stats
        self._prepare()

    def register(self, app: App, *, cache_control: str | None = None) -> None:
        super().register(app, cache_control=cache_control)
        self._prepare()

    def _prepare(self) -> None:
        """Build `_ready` from the held bodies, once `register` set cache-control."""
        cache_control = self._cache_control
        if not cache_control:
            return
        self._ready = {
            path: _Ready(self._hashed[path], cached, cache_control)
            for path, cached in self._cache.items()
            if path in self._hashed
        }

    async def __call__(self, context: Context, writer: Writer) -> None:
        path = context.match.params.get("path", "")
        ready = self._ready.get(path)
        if ready is not None:
            request = context.req.headers
            if request.unsafe_get(b"range") is None:
                # The common GET: everything but the encoding and the
                # validators was settled at load.
                _emit_ready(request, writer, ready)
                return
            await self._serve(
                context,
                writer,
                validator=ready.hashed.digest,
                size=len(ready.cached.content),
                modified=ready.modified,
                source=ready.hashed.source,
                cached=ready.cached,
            )
            return
        if not _is_relative(path):
            _not_found(writer)
            return
        hashed = self._hashed.get(path)
        cached = self._cache.get(path)
        if cached is not None and hashed is not None:
            await self._serve(
                context,
                writer,
                validator=hashed.digest,
                size=len(cached.content),
                modified=hashed.modified_ns / 1_000_000_000,
                source=hashed.source,
                cached=cached,
            )
            return
        if hashed is not None:
            await self._stream_pinned(context, writer, hashed)
            return
        if logical := self._catalog.get(path):
            writer.redirect(logical.url, 307)
            return
        _not_found(writer)

    async def _stream_pinned(
        self, context: Context, writer: Writer, entry: _Hashed
    ) -> None:
        """Stream a hashed file that is not in memory. 404 if the pin drifted."""
        opened = await _to_thread_open(_open_regular, entry.source)
        if opened is None:
            _not_found(writer)
            return
        fd, file_stat = opened
        try:
            if (file_stat.st_size, file_stat.st_mtime_ns) != (
                entry.size,
                entry.modified_ns,
            ):
                _not_found(writer)
                return
            await self._serve(
                context,
                writer,
                validator=entry.digest,
                size=entry.size,
                modified=entry.modified_ns / 1_000_000_000,
                source=entry.source,
                cached=None,
                fd=fd,
            )
        finally:
            os.close(fd)


class Files(_Mount):
    """Live files. `href()` builds the URL. GET uses ETag and Range.

    `href()` does not read the disk: it checks the path shape and builds the
    URL, like `Route.href`. A path that is missing, a directory, or an
    uncontained symlink is a 404 on GET.

    Pass `untrusted=True` for directories holding user uploads or other
    untrusted bytes: every served response then carries
    `content-security-policy: sandbox`, and active media types (HTML, XML,
    SVG, JavaScript) also get `content-disposition: attachment` so browsers
    download them instead of executing them in the site's origin. The 404
    for missing paths is left unchanged.
    """

    __slots__ = ("untrusted",)

    def __init__(
        self,
        directory: Path | str,
        url_prefix: str | None = None,
        *,
        include_hidden: bool = False,
        follow_symlinks: bool = False,
        content_types: Mapping[str, str | bytes] | None = None,
        untrusted: bool = False,
    ) -> None:
        if type(untrusted) is not bool:
            raise StarioError(
                "untrusted must be bool",
                help_text="Pass True or False, not 1 or 0.",
            )
        super().__init__(
            directory,
            url_prefix,
            include_hidden=include_hidden,
            follow_symlinks=follow_symlinks,
            content_types=content_types,
        )
        self.untrusted = untrusted

    def href(
        self,
        path: str,
        /,
        *,
        query: Mapping[str, object] | None = None,
        fragment: str | None = None,
    ) -> str:
        if not _is_relative(path):
            raise _bad_path(path)
        if not self.include_hidden and _is_hidden(path):
            raise _hidden(path)
        return self._route.href(path, query=query, fragment=fragment)

    def _load(self) -> None:
        stats = _empty_stats()
        for relative, path, file_stat in self._walk():
            identity = _identity(file_stat)
            budget = self.max_bytes - stats["retained_bytes"]
            try:
                if file_stat.st_size > self.max_file_size or file_stat.st_size > budget:
                    entry = None
                    after = file_stat
                else:
                    entry = self._hold(path, path.read_bytes(), budget, identity)
                    after = path.stat() if entry is not None else file_stat
            except FileNotFoundError:
                continue
            stats["files"] += 1
            if entry is None or _identity(after) != identity:
                if entry is None and file_stat.st_size <= self.max_file_size:
                    stats["budget_skipped_files"] += 1
                continue
            self._cache[relative] = entry
            _tally(stats, entry)
        stats["streamed_files"] = stats["files"] - stats["cached_files"]
        self.stats = stats

    def _resolve_open(self, path: str) -> tuple[int, Path, stat_result] | None:
        """Resolve then open in one worker-thread hop; fd first for cleanup.

        The opened file must be the one resolve() vetted (see
        `_opened_is_vetted`): Windows has no O_NOFOLLOW, and nothing guards
        intermediate directories. A mismatch resolves once more, so a deploy
        that replaces files serves the new file, while a swap that persists
        is a 404.
        """
        for _attempt in range(2):
            found = self.resolve(path)
            if found is None:
                return None
            source, vetted = found
            opened = _open_regular(source)
            if opened is None:
                return None
            fd, file_stat = opened
            if _opened_is_vetted(fd, file_stat, source, vetted):
                return fd, source, file_stat
            os.close(fd)
        return None

    async def __call__(self, context: Context, writer: Writer) -> None:
        path = context.match.params.get("path", "")
        if not _is_relative(path):
            _not_found(writer)
            return
        opened = await _to_thread_open(self._resolve_open, path)
        if opened is None:
            _not_found(writer)
            return
        fd, source, file_stat = opened
        try:
            entry = self._cache.get(path)
            if entry is not None and entry.identity != _identity(file_stat):
                # Another event-loop thread may have evicted it already.
                self._cache.pop(path, None)
                entry = None
            await self._serve(
                context,
                writer,
                validator=_stat_validator(file_stat),
                size=file_stat.st_size,
                modified=file_stat.st_mtime,
                source=source,
                cached=entry,
                fd=fd,
                untrusted=self.untrusted,
            )
        finally:
            os.close(fd)


__all__ = ["Assets", "Files"]
