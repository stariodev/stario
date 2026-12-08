# cython: language_level=3, boundscheck=False, wraparound=False, cdivision=True, freethreading_compatible=True
# cython: auto_pickle=False
"""HTTP/1.1 client protocol: the request writer and an llhttp response parser.

``ClientProtocol`` is an ``asyncio.Protocol`` for one connection. It needs
only ``write``, ``close``, ``is_closing`` and (optionally) ``pause_reading``
/ ``resume_reading`` from its transport, so the same object runs over a
socket, TLS, or the in-memory pair of ``AppTransport``.

One request at a time: ``send_request`` refuses while a response is still
due, so nothing is ever pipelined. The parser is strict (no lenient flags):
``Content-Length`` together with ``Transfer-Encoding``, two
``Content-Length`` fields, a bad chunk size, a 101, or a head larger than
``max_header_bytes`` fail the connection.

Errors are reported as text in ``failure``; the Python layer raises
``ProtocolError`` with it. This module imports nothing from ``stario.http``.

Both classes here are ``Ticked``: a loop's ``Connections`` tick compares
their deadlines in C, as it does the server's. ``Deadline`` holds one
request's (connect, exchange, idle) and cancels the waiting task when one
passes; a pooled ``ClientProtocol`` closes itself after
``idle_close_after`` seconds unused. No ``TimerHandle`` anywhere.
"""

from collections import deque
from threading import Lock

from libc.stdint cimport uint8_t
from libc.string cimport strlen
from cpython.bytes cimport PyBytes_AS_STRING, PyBytes_FromStringAndSize, PyBytes_GET_SIZE

from stario_cython.exchange cimport Headers, Ticked
from stario_cython.llhttp cimport (
    HPE_OK,
    HPE_PAUSED,
    HTTP_RESPONSE,
    llhttp_execute,
    llhttp_finish,
    llhttp_get_error_pos,
    llhttp_get_error_reason,
    llhttp_get_http_major,
    llhttp_get_http_minor,
    llhttp_get_status_code,
    llhttp_init,
    llhttp_resume,
    llhttp_settings_t,
    llhttp_should_keep_alive,
    llhttp_t,
    stario_parser_del,
    stario_parser_get_data,
    stario_parser_new,
    stario_parser_content_length,
    stario_parser_set_data,
    stario_settings_new,
)

cdef enum:
    ST_IDLE = 0
    ST_HEAD = 1      # request sent, waiting for the final response head
    ST_BODY = 2
    ST_DONE = 3
    ST_FAILED = 4

    # Body bytes held for a reader that is behind: reading pauses above HIGH
    # and resumes below LOW (a stream nobody reads stops the server).
    READ_HIGH = 256 * 1024
    READ_LOW = 64 * 1024
    # Below this, head and body go out in one write.
    JOIN_BODY = 16 * 1024
    # ``Headers`` keeps names up to this length.
    MAX_NAME = 253
    # Interim (1xx) responses before the final one.
    MAX_INTERIM = 10
    # A chunk-size line with its extensions.
    MAX_CHUNK_LINE = 16 * 1024
    # Status line bytes besides the reason phrase ("HTTP/1.1 200 " and CRLF).
    STATUS_LINE = 15
    # Why the parser paused: a chunk-size line starts, or one ended.
    LINE_STARTS = 1
    LINE_ENDS = 2

DEFAULT_MAX_HEADER_BYTES = 64 * 1024

# Which deadline of a ``Deadline`` passed.
FIRED_NONE = 0
FIRED_EXCHANGE = 1
FIRED_IDLE = 2
FIRED_CONNECT = 3
# A response whose body nobody started to read, idle_connection_timeout after its head.
FIRED_UNREAD = 4

cdef object _settings_lock = Lock()
cdef llhttp_settings_t* _SETTINGS = NULL

# Byte classes, filled once at import (under the import lock).
cdef uint8_t _TOKEN[256]
cdef uint8_t _VALUE[256]
cdef uint8_t _TARGET[256]
cdef uint8_t _AUTHORITY[256]


cdef void _init_tables() noexcept:
    cdef int i
    cdef const char* tchar = (
        b"!#$%&'*+-.^_`|~0123456789"
        b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
    )
    for i in range(256):
        _TOKEN[i] = 0
        # field-value: VCHAR, SP, HTAB, obs-text. No CR, LF, NUL, DEL.
        _VALUE[i] = 1 if (i == 0x09 or (0x20 <= i <= 0x7E) or i >= 0x80) else 0
        # request-target: visible ASCII only, so no space and no control.
        _TARGET[i] = 1 if 0x21 <= i <= 0x7E else 0
        _AUTHORITY[i] = 1 if (0x21 <= i <= 0x7E and i not in (0x2F, 0x3F, 0x23, 0x40, 0x5C)) else 0
    i = 0
    while tchar[i] != 0:
        _TOKEN[<uint8_t>tchar[i]] = 1
        i += 1


_init_tables()


cdef bint _all_in(const uint8_t* table, bytes data, bint allow_empty) noexcept:
    cdef const unsigned char* p = <const unsigned char*>PyBytes_AS_STRING(data)
    cdef Py_ssize_t n = PyBytes_GET_SIZE(data)
    cdef Py_ssize_t i
    if n == 0:
        return allow_empty
    for i in range(n):
        if not table[p[i]]:
            return False
    return True


cdef void _bind_settings():
    global _SETTINGS
    cdef llhttp_settings_t* settings
    if _SETTINGS != NULL:
        return
    _settings_lock.acquire()
    try:
        if _SETTINGS != NULL:
            return
        settings = stario_settings_new()
        if settings == NULL:
            raise MemoryError()
        settings.on_message_begin = _cb_message_begin
        settings.on_status = _cb_status
        settings.on_chunk_header = _cb_chunk_header
        settings.on_chunk_complete = _cb_chunk_complete
        settings.on_chunk_extension_name = _cb_chunk_extension
        settings.on_chunk_extension_value = _cb_chunk_extension
        settings.on_header_field = _cb_header_field
        settings.on_header_value = _cb_header_value
        settings.on_header_value_complete = _cb_header_value_complete
        settings.on_headers_complete = _cb_headers_complete
        settings.on_body = _cb_body
        settings.on_message_complete = _cb_message_complete
        _SETTINGS = settings
    finally:
        _settings_lock.release()


cdef int _cb_message_begin(llhttp_t* parser) noexcept:
    return (<ClientProtocol>stario_parser_get_data(parser))._on_message_begin()


cdef int _cb_status(llhttp_t* parser, const char* at, size_t n) noexcept:
    return (<ClientProtocol>stario_parser_get_data(parser))._on_status(n)


cdef int _cb_chunk_header(llhttp_t* parser) noexcept:
    return (<ClientProtocol>stario_parser_get_data(parser))._on_chunk_header()


cdef int _cb_chunk_complete(llhttp_t* parser) noexcept:
    return (<ClientProtocol>stario_parser_get_data(parser))._on_chunk_complete()


cdef int _cb_chunk_extension(llhttp_t* parser, const char* at, size_t n) noexcept:
    return (<ClientProtocol>stario_parser_get_data(parser))._on_chunk_extension(n)


cdef int _cb_header_field(llhttp_t* parser, const char* at, size_t n) noexcept:
    return (<ClientProtocol>stario_parser_get_data(parser))._on_header_field(at, n)


cdef int _cb_header_value(llhttp_t* parser, const char* at, size_t n) noexcept:
    return (<ClientProtocol>stario_parser_get_data(parser))._on_header_value(at, n)


cdef int _cb_header_value_complete(llhttp_t* parser) noexcept:
    return (<ClientProtocol>stario_parser_get_data(parser))._on_header_value_complete()


cdef int _cb_headers_complete(llhttp_t* parser) noexcept:
    return (<ClientProtocol>stario_parser_get_data(parser))._on_headers_complete()


cdef int _cb_body(llhttp_t* parser, const char* at, size_t n) noexcept:
    return (<ClientProtocol>stario_parser_get_data(parser))._on_body(at, n)


cdef int _cb_message_complete(llhttp_t* parser) noexcept:
    return (<ClientProtocol>stario_parser_get_data(parser))._on_message_complete()


cdef void _abort(object transport):
    """Drop the connection now; a transport without ``abort`` is closed."""
    try:
        transport.abort()
    except NotImplementedError:
        if not transport.is_closing():
            transport.close()


cdef class Deadline(Ticked):
    """One request's deadlines, compared by the loop's tick.

    - ``at``: loop time when the whole exchange must be over (0: none).
    - ``connect_at``: loop time when the connection being opened must be
      ready (0: not connecting).
    - ``idle``: the longest gap, in seconds, while a wait is open (0: none),
      measured from the loop time of the last progress. A gap is cut at the
      first tick after it passed, or at the byte that ends it, whichever
      comes first: never early, at most one tick late. The clock is read on
      progress only when ``idle`` is set.

    When one passes, ``fired`` says which. A waiting ``task`` (set only
    while the request waits) is cancelled, and the waiting code turns that
    into ``TimeoutError``. With no task waiting (a response nobody reads),
    ``on_expire()`` runs instead: it ends the connection and takes this
    deadline off the tick.
    """

    cdef public double at
    cdef public double connect_at
    cdef public double idle
    cdef double _last
    cdef object _time
    cdef public object task
    cdef public int fired
    cdef public object on_expire
    # False while connecting or waiting for a pool slot: no bytes are due,
    # so the idle timeout does not run (connect_timeout and ``at`` do).
    cdef public bint idle_on

    def __init__(self, double at=0.0, double idle=0.0, object loop=None):
        self.at = at
        self.connect_at = 0.0
        self.idle = idle
        self._last = 0.0
        self._time = loop.time if loop is not None else None
        self.task = None
        self.fired = FIRED_NONE
        self.on_expire = None
        self.idle_on = True

    cdef void tick(self, double now):
        cdef int kind
        if self.fired != FIRED_NONE:
            return
        if self.at > 0.0 and now >= self.at:
            kind = FIRED_EXCHANGE
        elif self.connect_at > 0.0 and now >= self.connect_at:
            kind = FIRED_CONNECT
        elif (
            self.idle > 0.0
            and self.idle_on
            and self.task is not None
            and self._last > 0.0
            and now - self._last >= self.idle
        ):
            kind = FIRED_IDLE
        else:
            return
        self._fire(kind)

    cdef void _fire(self, int kind):
        cdef object on_expire
        self.fired = kind
        if self.task is not None:
            self.task.cancel()
            return
        on_expire = self.on_expire
        if on_expire is not None:
            self.on_expire = None
            on_expire()

    cdef void _progress(self):
        cdef double now
        if (
            self.idle <= 0.0
            or not self.idle_on
            or self._time is None
            or self.fired != FIRED_NONE
        ):
            return
        now = self._time()
        if self.task is not None and self._last > 0.0 and now - self._last > self.idle:
            # The gap this byte ends was already too long.
            self._fire(FIRED_IDLE)
            return
        self._last = now

    def progress(self):
        """Bytes moved: the idle gap starts again (and is checked) now."""
        self._progress()

    def gap_passed(self):
        """A wait just ended: True (and ``fired``) if it lasted past ``idle``."""
        if self.idle <= 0.0 or not self.idle_on or self._time is None or self._last <= 0.0:
            return False
        if self.fired == FIRED_NONE and self._time() - self._last > self.idle:
            self.fired = FIRED_IDLE
        return self.fired == FIRED_IDLE

    def rearm(self):
        """A wait starts: the idle gap is measured from now."""
        if self.idle > 0.0 and self._time is not None:
            self._last = self._time()


cdef class ClientProtocol(Ticked):
    """One HTTP/1.1 client connection: write a request, parse its response.

    The reader side is pull-based: ``wait()`` returns a future that resolves
    on the next progress (head, body bytes, end, failure, close); ``read()``
    takes buffered body bytes. ``head_ready``, ``done``, ``failure`` and
    ``closed`` say where the exchange is.
    """

    cdef llhttp_t* _parser
    cdef readonly object transport
    cdef object _loop
    cdef int _state
    cdef bint _head_request
    cdef bint _interim
    cdef bint _keep_alive
    cdef bint _stray
    cdef readonly bint closed
    cdef readonly int status_code
    cdef readonly object http_version
    cdef readonly object headers
    cdef readonly object failure
    cdef readonly Py_ssize_t buffered
    cdef Py_ssize_t _max_header_bytes
    cdef Py_ssize_t _header_bytes
    cdef int _interims
    # Chunk-size lines: bytes fed so far, where the open line started (a
    # pause at the end of the head or of a chunk marks it), and the
    # extension bytes of the current line.
    cdef Py_ssize_t _fed
    cdef Py_ssize_t _line_start
    cdef bint _line_open
    cdef bint _last_chunk
    cdef Py_ssize_t _line_ext
    cdef bytearray _field
    cdef bytearray _value
    cdef bint _in_value
    cdef list _pairs
    cdef list _te
    cdef int _pause_kind
    cdef object _chunks
    cdef object _waiter
    cdef bint _reading_paused
    cdef bint _writing_paused
    cdef object _drain
    # Pool bookkeeping (the network transport; ``AppTransport`` leaves them).
    cdef bint _pooled
    cdef bint _unread
    cdef bint _no_reuse
    cdef double _close_at
    cdef public double idle_close_after
    cdef public object on_lost
    cdef public object pool_key
    cdef public Deadline deadline

    def __cinit__(self):
        _bind_settings()
        self._parser = stario_parser_new()
        if self._parser == NULL:
            raise MemoryError()
        llhttp_init(self._parser, HTTP_RESPONSE, _SETTINGS)
        stario_parser_set_data(self._parser, <void*>self)

    def __dealloc__(self):
        if self._parser != NULL:
            stario_parser_del(self._parser)
            self._parser = NULL

    def __init__(self, loop, *, Py_ssize_t max_header_bytes=DEFAULT_MAX_HEADER_BYTES):
        self._loop = loop
        self._max_header_bytes = max_header_bytes
        self.transport = None
        self.closed = False
        self._state = ST_IDLE
        self._chunks = deque()
        self._waiter = None
        self._drain = None
        self._field = bytearray()
        self._value = bytearray()
        self._pairs = []
        self._pooled = False
        self._unread = False
        self._no_reuse = False
        self._close_at = 0.0
        self.idle_close_after = 0.0
        self.on_lost = None
        self.pool_key = None
        self.deadline = None
        self._clear_response()

    # -- the tick (pooled connections) ------------------------------------

    cdef void tick(self, double now):
        cdef Deadline deadline
        if not (self._pooled or self._unread) or self.idle_close_after <= 0.0:
            return
        if self._close_at == 0.0:
            self._close_at = now + self.idle_close_after
        elif now >= self._close_at:
            if self._unread:
                # A response handed out whose body nobody started to read:
                # it holds a pool slot, so it ends as an idle connection does.
                self._unread = False
                deadline = self.deadline
                if deadline is not None and deadline.task is None and deadline.fired == FIRED_NONE:
                    deadline._fire(FIRED_UNREAD)  # ends the connection, unwatches
                if not self.closed and self.transport is not None:
                    _abort(self.transport)
                return
            self._pooled = False
            self.close()

    @property
    def unread(self):
        """True from the response head being handed out until its body is first read."""
        return self._unread

    @unread.setter
    def unread(self, bint value):
        self._unread = value
        self._close_at = 0.0

    cdef void drain(self):
        # The loop's server is draining: no connection is kept for reuse.
        self._no_reuse = True
        if self._pooled:
            self._pooled = False
            self.close()

    @property
    def pooled(self):
        """True while the connection waits in a pool; its idle deadline runs."""
        return self._pooled

    @pooled.setter
    def pooled(self, bint value):
        self._pooled = value
        self._close_at = 0.0

    def no_reuse(self):
        """Never put this connection back in a pool."""
        self._no_reuse = True

    @property
    def received(self):
        """Whether any byte of the current response arrived."""
        return self._fed > 0

    cdef void _clear_response(self):
        self.status_code = 0
        self.http_version = None
        self.headers = None
        self.failure = None
        self.buffered = 0
        self._head_request = False
        self._interim = False
        self._keep_alive = False
        self._stray = False
        self._header_bytes = 0
        self._interims = 0
        self._fed = 0
        self._line_start = 0
        self._line_open = False
        self._last_chunk = False
        self._line_ext = 0
        self._in_value = False
        del self._field[:]
        del self._value[:]
        self._pairs = []
        self._te = []
        self._pause_kind = 0
        self._chunks.clear()

    # -- asyncio protocol ---------------------------------------------------

    def connection_made(self, transport):
        self.transport = transport

    def data_received(self, data):
        cdef bytes raw = bytes(data)
        cdef const char* base = PyBytes_AS_STRING(raw)
        cdef Py_ssize_t n = PyBytes_GET_SIZE(raw)
        cdef Py_ssize_t offset = 0
        cdef int err
        cdef const char* reason
        if self._state == ST_FAILED or n == 0:
            return
        if self.deadline is not None:
            self.deadline._progress()
        if self._state == ST_IDLE or self._state == ST_DONE:
            # Bytes nobody asked for: this connection can carry no more.
            self._stray = True
            return
        while True:
            err = llhttp_execute(self._parser, base + offset, <size_t>(n - offset))
            if err != HPE_PAUSED:
                break
            # Paused where a chunk-size line starts or ends: exact offsets,
            # so the outcome never depends on how the bytes were split.
            offset = <Py_ssize_t>(llhttp_get_error_pos(self._parser) - base)
            llhttp_resume(self._parser)
            if self._pause_kind == LINE_STARTS:
                self._line_start = self._fed + offset
            elif self._fed + offset - self._line_start > MAX_CHUNK_LINE:
                self._fed += n
                self.failure = self._chunk_line_failure()
                self._fail()
                return
            if offset >= n:
                err = HPE_OK
                break
        self._fed += n
        if err == HPE_OK:
            if self._line_open and self._fed - self._line_start > MAX_CHUNK_LINE:
                self.failure = self._chunk_line_failure()
                self._fail()
            return
        if self._state == ST_DONE:
            # Stopped by bytes after the end of the message (``_stray``).
            return
        if self.failure is None:
            reason = llhttp_get_error_reason(self._parser)
            self.failure = "Invalid HTTP response: " + (
                reason[:strlen(reason)].decode("latin-1") if reason != NULL else "parse error"
            )
        self._fail()

    cdef object _chunk_line_failure(self):
        return f"A chunk-size line (with its extensions) is longer than {MAX_CHUNK_LINE} bytes"

    def eof_received(self):
        self._end_of_input()
        return False

    def connection_lost(self, exc):
        cdef object on_lost
        self.closed = True
        self._pooled = False
        self._unread = False
        self._end_of_input()
        self._wake()
        if self._drain is not None and not self._drain.done():
            self._drain.set_result(None)
        on_lost = self.on_lost
        if on_lost is not None:
            self.on_lost = None
            on_lost(self)

    def pause_writing(self):
        self._writing_paused = True

    def resume_writing(self):
        self._writing_paused = False
        if self.deadline is not None:
            self.deadline._progress()
        if self._drain is not None and not self._drain.done():
            self._drain.set_result(None)

    cdef void _end_of_input(self):
        cdef int err
        if self._state == ST_BODY:
            # A close-delimited body ends here; any other framing cut short
            # is an error ("Invalid EOF state").
            err = llhttp_finish(self._parser)
            if err != HPE_OK and self._state != ST_DONE:
                self.failure = "The connection closed in the middle of the response body"
                self._fail()
        elif self._state == ST_HEAD:
            self.failure = "The connection closed before the response head arrived"
            self._fail()

    cdef void _fail(self):
        self._state = ST_FAILED
        self._keep_alive = False
        if self.transport is not None:
            # A peer that broke HTTP gets no graceful close.
            _abort(self.transport)
        self._wake()

    cdef void _wake(self):
        cdef object waiter = self._waiter
        if waiter is not None:
            self._waiter = None
            if not waiter.done():
                waiter.set_result(None)

    # -- llhttp callbacks ---------------------------------------------------

    cdef int _over_limit(self, size_t n) noexcept:
        self._header_bytes += <Py_ssize_t>n
        if self._header_bytes > self._max_header_bytes:
            self.failure = (
                f"The response head is larger than max_header_bytes "
                f"({self._max_header_bytes} bytes)"
            )
            return 1
        return 0

    cdef int _on_message_begin(self) noexcept:
        if self._state == ST_DONE:
            # A second message nobody asked for: this connection is spent.
            self._stray = True
            return -1
        if self._over_limit(STATUS_LINE):
            return -1
        self._interim = False
        self._in_value = False
        del self._field[:]
        del self._value[:]
        self._pairs = []
        self._te = []
        return 0

    cdef int _on_status(self, size_t n) noexcept:
        return -1 if self._over_limit(n) else 0

    cdef int _on_chunk_header(self) noexcept:
        # The chunk size is in content_length here; 0 is the last chunk.
        self._last_chunk = stario_parser_content_length(self._parser) == 0
        self._line_open = False
        self._line_ext = 0
        self._pause_kind = LINE_ENDS  # measure the line where it ended
        return HPE_PAUSED

    cdef int _on_chunk_complete(self) noexcept:
        if self._last_chunk:
            return 0  # the message ends here; no line follows
        self._line_open = True
        self._pause_kind = LINE_STARTS
        return HPE_PAUSED

    cdef int _on_chunk_extension(self, size_t n) noexcept:
        self._line_ext += <Py_ssize_t>n
        if self._line_ext > MAX_CHUNK_LINE:
            self.failure = self._chunk_line_failure()
            return -1
        return 0

    cdef int _on_header_field(self, const char* at, size_t n) noexcept:
        if self._over_limit(n + 4):
            return -1
        if self._in_value:
            self._commit_pair()
        self._field.extend(PyBytes_FromStringAndSize(at, <Py_ssize_t>n))
        return 0

    cdef int _on_header_value(self, const char* at, size_t n) noexcept:
        if self._over_limit(n):
            return -1
        self._in_value = True
        self._value.extend(PyBytes_FromStringAndSize(at, <Py_ssize_t>n))
        return 0

    cdef int _on_header_value_complete(self) noexcept:
        self._commit_pair()
        return 0

    cdef void _commit_pair(self):
        cdef bytes name
        cdef bytes value
        if self._state == ST_HEAD:
            # Trailers (after the head) are read and dropped.
            name = bytes(self._field).lower()
            value = bytes(self._value)
            if name == b"transfer-encoding":
                self._te.append(value)
            self._pairs.append((name, value.strip(b" \t")))
        del self._field[:]
        del self._value[:]
        self._in_value = False

    cdef int _on_headers_complete(self) noexcept:
        cdef int status = llhttp_get_status_code(self._parser)
        cdef int major
        cdef int minor
        cdef bint chunked
        cdef Headers headers
        if status == 101:
            self.failure = "The server switched protocols (101), but no upgrade was asked for"
            return -1
        major = llhttp_get_http_major(self._parser)
        minor = llhttp_get_http_minor(self._parser)
        if major != 1 or minor > 1:
            self.failure = f"The response is HTTP/{major}.{minor}; only HTTP/1.0 and 1.1 are read here"
            return -1
        if status < 100:
            self.failure = f"The response status {status} is below 100"
            return -1
        if 100 <= status < 200:
            # Interim response: skipped; the final one follows.
            self._interims += 1
            if self._interims > MAX_INTERIM:
                self.failure = f"More than {MAX_INTERIM} interim (1xx) responses before the final one"
                return -1
            self._interim = True
            self._pairs = []
            return 0
        # Exactly one field holding exactly "chunked" (any case, spaces
        # around it); anything else could be framed differently by llhttp.
        chunked = bool(self._te)
        if chunked and (
            len(self._te) != 1 or (<bytes>self._te[0]).strip(b" ").lower() != b"chunked"
        ):
            self.failure = (
                f"Transfer-Encoding {b', '.join(self._te).decode('latin-1')!r} is not "
                "read; only a single 'chunked' is"
            )
            return -1
        headers = Headers()
        for name, value in self._pairs:
            if PyBytes_GET_SIZE(name) > MAX_NAME:
                self.failure = f"A response header name is longer than {MAX_NAME} bytes"
                return -1
            headers.c_add(name, value)
        self._pairs = []
        self.headers = headers
        self.status_code = status
        self.http_version = "HTTP/%d.%d" % (major, minor)
        self._state = ST_BODY
        self._wake()
        if self._head_request:
            return 1  # no body, whatever the headers say
        if chunked and status != 204 and status != 304:
            # The first chunk-size line starts here: pause to note where.
            self._line_open = True
            self._pause_kind = LINE_STARTS
            return HPE_PAUSED
        return 0

    cdef int _on_body(self, const char* at, size_t n) noexcept:
        if self._interim:
            return 0
        self._chunks.append(PyBytes_FromStringAndSize(at, <Py_ssize_t>n))
        self.buffered += <Py_ssize_t>n
        if self.buffered > READ_HIGH and not self._reading_paused:
            self._pause_reading()
        self._wake()
        return 0

    cdef int _on_message_complete(self) noexcept:
        if self._interim:
            self._interim = False
            return 0
        self._keep_alive = llhttp_should_keep_alive(self._parser) != 0
        self._line_open = False
        self._state = ST_DONE
        self._wake()
        return 0

    cdef void _pause_reading(self):
        if self.transport is None:
            return
        try:
            self.transport.pause_reading()
            self._reading_paused = True
        except (AttributeError, NotImplementedError, RuntimeError):
            pass

    # -- writer -------------------------------------------------------------

    def send_request(
        self,
        bytes method not None,
        bytes target not None,
        bytes authority not None,
        Headers headers not None,
        object body=None,
        bint chunked=False,
        bint head=False,
        bint host_as_header=False,
        bint absolute=False,
    ):
        """Write a request head (and a bytes body) after checking every byte.

        ``body`` bytes go out with ``Content-Length``; ``chunked`` sends
        ``Transfer-Encoding: chunked`` and the body follows through
        ``send_chunk`` / ``end_chunks``; neither sends no body. Raises
        ``ValueError`` before writing anything when a byte is not allowed.
        ``host_as_header`` checks ``authority`` as any header value instead
        of as a host (``TestClient`` sends a test's own ``host`` header).
        ``absolute`` takes an ``http://`` target in absolute form (a request
        to an HTTP proxy) and nothing else.
        """
        cdef bytearray out
        cdef Py_ssize_t i
        cdef bytes wire
        cdef bytes line
        cdef bytes name
        if self._state == ST_DONE and self.reusable:
            llhttp_init(self._parser, HTTP_RESPONSE, _SETTINGS)
            stario_parser_set_data(self._parser, <void*>self)
            self._clear_response()
            self._state = ST_IDLE
        if self._state != ST_IDLE or self.closed or self.transport is None or self.transport.is_closing():
            raise RuntimeError(
                "This connection cannot take a request: a response is still due, "
                "or it is closed. Open a new connection."
            )
        if body is not None and chunked:
            raise ValueError("Pass a bytes body or chunked=True, not both.")
        if not _all_in(_TOKEN, method, False):
            raise ValueError(f"Invalid request method {method!r}: use a token such as GET.")
        if not _all_in(_TARGET, target, False) or (
            not target.startswith(b"http://")
            if absolute
            else (target[0] != 0x2F and target != b"*")
        ):
            raise ValueError(
                f"Invalid request target {target!r}: it must start with '/' and hold no "
                "space or control character (percent-encode them)."
            )
        if not (
            _all_in(_VALUE, authority, False)
            if host_as_header
            else _all_in(_AUTHORITY, authority, False)
        ):
            raise ValueError(f"Invalid host {authority!r} for the Host header.")
        out = bytearray()
        out += method
        out += b" "
        out += target
        out += b" HTTP/1.1\r\nhost: "
        out += authority
        out += b"\r\n"
        for i in range(headers._n):
            wire = <bytes>headers._names[i]
            line = <bytes>headers._values[i]
            # Stored as b"name: " and b"value\r\n".
            name = wire[:PyBytes_GET_SIZE(wire) - 2]
            if not _all_in(_TOKEN, name, False):
                raise ValueError(f"Invalid header name {name!r}.")
            if not _all_in(_VALUE, line[:PyBytes_GET_SIZE(line) - 2], True):
                raise ValueError(
                    f"Invalid value for header {name.decode('latin-1')!r}: "
                    "CR, LF, NUL and other control characters are not allowed."
                )
            if name == b"host" or name == b"content-length" or name == b"transfer-encoding":
                raise ValueError(
                    f"Do not set {name.decode('latin-1')!r} yourself: the client writes it "
                    "from the URL and the body."
                )
            out += wire
            out += line
        if chunked:
            out += b"transfer-encoding: chunked\r\n"
        elif body is not None:
            out += b"content-length: %d\r\n" % len(body)
        out += b"\r\n"
        self._head_request = head
        self._state = ST_HEAD
        if body is not None and len(body) <= JOIN_BODY:
            out += body
            self.transport.write(bytes(out))
        else:
            self.transport.write(bytes(out))
            if body is not None:
                self.transport.write(body)

    def send_chunk(self, bytes data not None):
        """Write one chunk of a chunked body (an empty one writes nothing)."""
        cdef Py_ssize_t n = PyBytes_GET_SIZE(data)
        if n == 0 or self.transport is None or self.transport.is_closing():
            return
        self.transport.write(b"%x\r\n" % n + data + b"\r\n")

    def end_chunks(self):
        """Write the last chunk."""
        if self.transport is not None and not self.transport.is_closing():
            self.transport.write(b"0\r\n\r\n")

    def drain_waiter(self):
        """A future to await before writing more, or None when writing is open."""
        if not self._writing_paused or self.closed:
            return None
        if self._drain is None or self._drain.done():
            self._drain = self._loop.create_future()
        return self._drain

    # -- reader -------------------------------------------------------------

    def wait(self):
        """A future that resolves on the next progress of the response."""
        if self._waiter is None or self._waiter.done():
            self._waiter = self._loop.create_future()
        return self._waiter

    def read(self):
        """The next buffered body bytes, or None when none are buffered."""
        cdef bytes chunk
        self._unread = False  # someone reads: the body is the caller's to finish
        if not self._chunks:
            return None
        chunk = self._chunks.popleft()
        self.buffered -= PyBytes_GET_SIZE(chunk)
        if self._reading_paused and self.buffered < READ_LOW and self.transport is not None:
            self._reading_paused = False
            self.transport.resume_reading()
        return chunk

    def close(self):
        """Close the connection (a response that was not read to the end ends here).

        A connection between exchanges with nothing left to write closes
        gracefully; any other is aborted at once, so a peer that stopped
        reading cannot hold the socket open while a close waits to flush.
        """
        cdef object transport = self.transport
        cdef Py_ssize_t pending = 0
        if transport is None:
            return
        try:
            pending = transport.get_write_buffer_size()
        except (AttributeError, NotImplementedError):
            pending = 0
        if (self._state == ST_IDLE or self._state == ST_DONE) and pending == 0:
            if not transport.is_closing():
                transport.close()
        else:
            _abort(transport)

    @property
    def head_ready(self):
        return self.headers is not None

    @property
    def done(self):
        return self._state == ST_DONE

    @property
    def reusable(self):
        """Read to the end, and neither side asked to close."""
        return (
            self._state == ST_DONE
            and self._keep_alive
            and not self._stray
            and not self._chunks
            and not self.closed
            and not self._no_reuse
        )
