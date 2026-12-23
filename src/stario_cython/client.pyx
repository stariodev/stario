# cython: language_level=3, boundscheck=False, wraparound=False, cdivision=True, freethreading_compatible=True
# cython: auto_pickle=False
"""The native side of ``stario.http.client``.

- ``ClientProtocol``: HTTP/1.1, the request writer and an llhttp response
  parser.
- ``H2Connection`` / ``H2Stream``: HTTP/2 on an nghttp2 client session.
- ``Deadline``: one request's deadlines.
- ``EventReader``: the server-sent events reader behind ``iter_events``.
- ``check_request``, ``plain_url``, ``split_plain``: the checks and the
  plain-URL split every request runs.

The process-wide immortal helpers (``freeze``, ``freeze_code``, ``Shared``)
are in ``stario_cython.exchange``.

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

``ClientProtocol``, ``H2Connection`` and ``Deadline`` are ``Ticked``: a
loop's ``Connections`` tick compares their deadlines in C, as it does the
server's. ``Deadline`` holds one request's (connect, exchange, idle) and
cancels the waiting task when one passes; a pooled ``ClientProtocol``
closes itself after ``idle_close_after`` seconds unused. No
``TimerHandle`` anywhere.
"""

from collections import deque

cimport cython
from libc.stdint cimport int32_t, uint8_t, uint32_t, uint64_t
from libc.stdlib cimport free, malloc
from libc.string cimport memchr, memcmp, memcpy, strlen

cdef extern from "Python.h":
    Py_ssize_t PY_SSIZE_T_MAX
from cpython.bytearray cimport (
    PyByteArray_AS_STRING,
    PyByteArray_FromStringAndSize,
    PyByteArray_GET_SIZE,
    PyByteArray_Resize,
)
from cpython.bytes cimport PyBytes_AS_STRING, PyBytes_FromStringAndSize, PyBytes_GET_SIZE
from cpython.list cimport PyList_GET_ITEM
from cpython.object cimport PyObject

from stario_cython.exchange cimport Headers, Ticked, header_name_table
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
    llhttp_settings_t,
    llhttp_should_keep_alive,
    llhttp_t,
    stario_parser_del,
    stario_parser_get_data,
    stario_parser_new,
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
    # Body pieces shorter than SMALL_PIECE are joined, up to JOINED bytes,
    # so a peer that sends many tiny chunks or DATA frames costs their
    # bytes, not an object each.
    SMALL_PIECE = 4096
    JOINED = 64 * 1024
    # Below this, head and body go out in one write.
    JOIN_BODY = 16 * 1024
    # ``Headers`` keeps names up to this length.
    MAX_NAME = 253
    # Interim (1xx) responses before the final one.
    MAX_INTERIM = 10
    # The extensions of one chunk-size line.
    MAX_CHUNK_LINE = 16 * 1024
    # CR and LF bytes skipped before a status line (RFC 9112 section 2.2).
    MAX_LEADING_LINE_ENDS = 32
    # Status line bytes besides the reason phrase ("HTTP/1.1 200 " and CRLF).
    STATUS_LINE = 15

# The server's default too (stario.http.request); kept here because this
# module imports nothing from stario.http.
DEFAULT_MAX_HEADER_BYTES = 64 * 1024

# Which deadline of a ``Deadline`` passed.
FIRED_NONE = 0
FIRED_EXCHANGE = 1
FIRED_IDLE = 2
FIRED_CONNECT = 3
# A response whose body nobody started to read, idle_connection_timeout after its head.
FIRED_UNREAD = 4

cdef llhttp_settings_t* _SETTINGS = NULL  # built at import (_bind_settings)


cdef extern from "Python.h":
    object PyObject_CallNoArgs(PyObject* func)

# Called from C on the request path: a raw pointer reads no refcount (the
# module's own `deque` name keeps the type alive).
cdef PyObject* _deque_type = <PyObject*>deque


cdef inline object _new_deque():
    return PyObject_CallNoArgs(_deque_type)

# Byte classes, filled once at import (under the import lock). A method or
# field name is a token (RFC 9110 tchar): the server's own name table, so the
# two sides accept the same names.
cdef const uint8_t* _TOKEN = header_name_table()
cdef uint8_t _VALUE[256]
cdef uint8_t _TARGET[256]
cdef uint8_t _AUTHORITY[256]
# Plain URLs (``plain_url``): a host name or IPv4 address; the path bytes
# that percent-encoding keeps; a query (visible ASCII, no fragment).
cdef uint8_t _HOSTCH[256]
cdef uint8_t _PATHCH[256]
cdef uint8_t _QUERYCH[256]


cdef void _init_tables() noexcept:
    cdef int i
    for i in range(256):
        # field-value: VCHAR, SP, HTAB, obs-text. No CR, LF, NUL, DEL.
        _VALUE[i] = 1 if (i == 0x09 or (0x20 <= i <= 0x7E) or i >= 0x80) else 0
        # request-target: visible ASCII only, so no space and no control.
        _TARGET[i] = 1 if 0x21 <= i <= 0x7E else 0
        _AUTHORITY[i] = 1 if (0x21 <= i <= 0x7E and i not in (0x2F, 0x3F, 0x23, 0x40, 0x5C)) else 0
        alnum = (0x30 <= i <= 0x39) or (0x41 <= i <= 0x5A) or (0x61 <= i <= 0x7A)
        _HOSTCH[i] = 1 if alnum or i in (0x2D, 0x2E, 0x5F) else 0  # - . _
        # urllib.parse.quote's always-safe bytes and the client's path-safe
        # ones (/%!$&'()*+,;=:@~): a path of only these is sent as written.
        _PATHCH[i] = 1 if alnum or i in (
            0x2D, 0x2E, 0x5F, 0x7E, 0x2F, 0x25, 0x21, 0x24, 0x26, 0x27,
            0x28, 0x29, 0x2A, 0x2B, 0x2C, 0x3B, 0x3D, 0x3A, 0x40,
        ) else 0
        _QUERYCH[i] = 1 if 0x21 <= i <= 0x7E and i != 0x23 and i != 0x5C else 0


_init_tables()


# -- plain URLs ------------------------------------------------------------------
#
# Every request's URL is checked, encoded and split (client, transport,
# request writer). `urllib.parse.urlsplit` keeps a process-wide cache behind
# a lock, and `quote` another: on a free-threaded build every loop would
# queue on them (rule 2 of section 7). Most URLs are plain, so they are
# read here in C with no shared state; anything else takes the urllib path,
# which decides (and words the error) exactly as before.

cdef extern from "Python.h":
    bint PyUnicode_IS_ASCII(object o)
    void* PyUnicode_DATA(object o)
    Py_ssize_t PyUnicode_GET_LENGTH(object o)


cdef Py_ssize_t _plain(
    str url, Py_ssize_t* host_end, Py_ssize_t* netloc_end, Py_ssize_t* query_at,
    long* port,
) noexcept:
    """Where the host starts (7 or 8), or -1 when ``url`` is not plain.

    Plain: ``http://`` or ``https://`` (lowercase), a host of letters,
    digits, ``.``, ``-`` and ``_``, an optional port from 1 to 65535, then
    nothing, or a path of bytes that percent-encoding keeps and an optional
    query of visible ASCII. No userinfo, no IPv6 literal, no fragment, no
    backslash, no space or control byte, nothing outside ASCII. For such a
    URL ``urlsplit`` gives the same parts, and ``quote`` changes nothing.
    """
    cdef const uint8_t* p
    cdef Py_ssize_t n, i, start, digits
    cdef long value
    if not PyUnicode_IS_ASCII(url):
        return -1
    p = <const uint8_t*>PyUnicode_DATA(url)
    n = PyUnicode_GET_LENGTH(url)
    if n > 8 and memcmp(p, b"https://", 8) == 0:
        start = 8
    elif n > 7 and memcmp(p, b"http://", 7) == 0:
        start = 7
    else:
        return -1
    i = start
    while i < n and _HOSTCH[p[i]]:
        i += 1
    if i == start:
        return -1
    host_end[0] = i
    port[0] = 0
    if i < n and p[i] == 0x3A:  # ':'
        i += 1
        value = 0
        digits = 0
        while i < n and 0x30 <= p[i] <= 0x39 and digits < 6:
            value = value * 10 + (p[i] - 0x30)
            i += 1
            digits += 1
        if digits == 0 or digits > 5 or value == 0 or value > 65535:
            return -1
        port[0] = value
    netloc_end[0] = i
    if i < n and p[i] != 0x2F and p[i] != 0x3F:  # '/' or '?'
        return -1
    while i < n and p[i] != 0x3F:
        if not _PATHCH[p[i]]:
            return -1
        i += 1
    query_at[0] = i
    while i < n:
        if not _QUERYCH[p[i]]:
            return -1
        i += 1
    return start


def plain_url(str url not None):
    """``url`` as the client sends it, when it is plain (see ``_plain``); else None.

    The same result as ``absolute_url`` gives without params: an empty path
    becomes ``/``, an empty query is dropped. The string itself when it is
    already in that form.
    """
    cdef Py_ssize_t host_end, netloc_end, query_at, n
    cdef long port
    if _plain(url, &host_end, &netloc_end, &query_at, &port) < 0:
        return None
    n = PyUnicode_GET_LENGTH(url)
    if query_at == n - 1:  # a bare "?" ends it: no query
        url = url[:query_at]
        n -= 1
        query_at = n
    if netloc_end == query_at:  # no path
        return url[:netloc_end] + "/" + url[netloc_end:]
    return url


def split_plain(str url not None):
    """``(scheme, host, port, authority, target)`` of a plain URL; else None.

    ``host`` is lowercase and ``port`` the effective one (80 or 443 when the
    URL names none); ``authority`` (as written) and the request-target
    ``target`` are ASCII bytes, as the request writer sends them.
    """
    cdef Py_ssize_t start, host_end, netloc_end, query_at, n
    cdef long port
    start = _plain(url, &host_end, &netloc_end, &query_at, &port)
    if start < 0:
        return None
    n = PyUnicode_GET_LENGTH(url)
    if query_at == n - 1:
        n -= 1
    scheme = "https" if start == 8 else "http"
    if port == 0:
        port = 443 if start == 8 else 80
    target = url[netloc_end:n]
    if netloc_end == query_at:
        target = "/" + target
    return (
        scheme,
        url[start:host_end].lower(),
        port,
        url[start:netloc_end].encode("ascii"),
        target.encode("ascii"),
    )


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


cdef inline bint _all_in_raw(
    const uint8_t* table, const char* raw, Py_ssize_t n, bint allow_empty
) noexcept:
    cdef const uint8_t* p = <const uint8_t*>raw
    cdef Py_ssize_t i
    if n == 0:
        return allow_empty
    for i in range(n):
        if not table[p[i]]:
            return False
    return True


cdef inline int _ba_append_raw(bytearray buf, const char* at, Py_ssize_t n) except -1:
    cdef Py_ssize_t cur = PyByteArray_GET_SIZE(buf)
    if n <= 0:
        return 0
    if n > PY_SSIZE_T_MAX - cur:
        raise MemoryError()
    if PyByteArray_Resize(buf, cur + n) < 0:
        raise MemoryError()
    memcpy(PyByteArray_AS_STRING(buf) + cur, at, <size_t>n)
    return 0


cdef Py_ssize_t _check_fields(bytes method, Headers headers, bint sized=False) except -2:
    """The method and every header field as either protocol may send them.

    One check for HTTP/1.1 and HTTP/2, so the two never differ; the
    transport also runs it before it takes a connection.

    ``sized``: the request streams a body of a length the caller declares.
    Then exactly one ``content-length`` is allowed, a canonical non-negative
    integer, and it is returned; otherwise ``content-length`` is refused and
    -1 is returned.
    """
    cdef Py_ssize_t i, j
    cdef Py_ssize_t declared = -1
    cdef Py_ssize_t nlen, vlen, val
    cdef const char* np
    cdef const char* vp
    cdef uint8_t ch
    cdef bytes wire
    cdef bytes line
    cdef bytes name
    cdef bytes digits
    if not _all_in(_TOKEN, method, False):
        raise ValueError(f"Invalid request method {method!r}: use a token such as GET.")
    for i in range(headers._n):
        wire = <bytes>PyList_GET_ITEM(headers._names, i)
        line = <bytes>PyList_GET_ITEM(headers._values, i)
        # Stored as lowercased b"name: " and b"value\r\n".
        np = PyBytes_AS_STRING(wire)
        nlen = PyBytes_GET_SIZE(wire) - 2
        vp = PyBytes_AS_STRING(line)
        vlen = PyBytes_GET_SIZE(line) - 2
        if not _all_in_raw(_TOKEN, np, nlen, False):
            name = wire[:nlen]
            raise ValueError(f"Invalid header name {name!r}.")
        if not _all_in_raw(_VALUE, vp, vlen, True):
            name = wire[:nlen]
            raise ValueError(
                f"Invalid value for header {name.decode('latin-1')!r}: "
                "CR, LF, NUL and other control characters are not allowed."
            )
        if nlen == 14 and memcmp(np, "content-length", 14) == 0:
            if sized:
                if declared >= 0:
                    raise ValueError("Set content-length once: a request has one length.")
                if vlen == 0 or vlen > 15 or (vp[0] == '0' and vlen > 1):
                    digits = line[:vlen]
                    raise ValueError(
                        "content-length must be a non-negative integer in plain "
                        f"digits, not {digits.decode('latin-1')!r}."
                    )
                val = 0
                for j in range(vlen):
                    ch = <uint8_t>vp[j]
                    if ch < 0x30 or ch > 0x39:
                        digits = line[:vlen]
                        raise ValueError(
                            "content-length must be a non-negative integer in plain "
                            f"digits, not {digits.decode('latin-1')!r}."
                        )
                    val = val * 10 + (ch - 0x30)
                declared = val
            else:
                raise ValueError(
                    "Do not set 'content-length' yourself: the client writes it "
                    "from the URL and the body (only a streamed body may declare its "
                    "own length)."
                )
        elif (
            (nlen == 4 and memcmp(np, "host", 4) == 0)
            or (nlen == 17 and memcmp(np, "transfer-encoding", 17) == 0)
        ):
            name = wire[:nlen]
            raise ValueError(
                f"Do not set {name.decode('latin-1')!r} yourself: the client writes it "
                "from the URL and the body (only a streamed body may declare its "
                "own length)."
            )
    if sized and declared < 0:
        raise ValueError("A sized body needs a content-length header.")
    return declared


def check_request(bytes method not None, Headers headers not None, bint sized=False):
    """Raise ``ValueError`` for a method or header field that cannot be sent.

    ``send_request`` and ``submit`` run the same check; a transport calls
    this first, so a request that cannot go out never takes a connection.
    ``sized=True`` is for a streamed body whose length the caller declares
    in ``content-length``: that header is then allowed (once, as plain
    digits) and its value is returned. Otherwise it returns -1.
    """
    return _check_fields(method, headers, sized)


cdef void _bind_settings() except *:
    """The llhttp settings for response mode, built once, at import.

    Under the import lock, before any thread can make a ``ClientProtocol``,
    and never changed afterwards: every thread reads ``_SETTINGS`` with no
    lock. (A first build from ``__cinit__`` behind a check of the pointer
    raced on free-threaded builds: the thread sanitizer saw another thread
    read ``_SETTINGS`` while one wrote it, and on ARM the pointer could be
    seen before the fields it points to.)
    """
    global _SETTINGS
    cdef llhttp_settings_t* settings = stario_settings_new()
    if settings == NULL:
        raise MemoryError()
    settings.on_message_begin = _cb_message_begin
    settings.on_status = _cb_status
    settings.on_chunk_header = _cb_chunk_header
    settings.on_chunk_extension_name = _cb_chunk_extension
    settings.on_chunk_extension_value = _cb_chunk_extension
    settings.on_header_field = _cb_header_field
    settings.on_header_value = _cb_header_value
    settings.on_header_value_complete = _cb_header_value_complete
    settings.on_headers_complete = _cb_headers_complete
    settings.on_body = _cb_body
    settings.on_message_complete = _cb_message_complete
    _SETTINGS = settings


cdef int _cb_message_begin(llhttp_t* parser) noexcept:
    return (<ClientProtocol>stario_parser_get_data(parser))._on_message_begin()


cdef int _cb_status(llhttp_t* parser, const char* at, size_t n) noexcept:
    return (<ClientProtocol>stario_parser_get_data(parser))._on_status(n)


cdef int _cb_chunk_header(llhttp_t* parser) noexcept:
    return (<ClientProtocol>stario_parser_get_data(parser))._on_chunk_header()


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


_bind_settings()


cdef int _keep_piece(object chunks, const char* data, Py_ssize_t n) except -1:
    """Append body bytes to ``chunks``; small pieces share one bytearray."""
    cdef object last
    cdef Py_ssize_t size
    if n >= SMALL_PIECE:
        chunks.append(PyBytes_FromStringAndSize(data, n))
        return 0
    if chunks:
        last = chunks[len(chunks) - 1]
        if type(last) is bytearray:
            size = PyByteArray_GET_SIZE(last)
            if size < JOINED:
                if PyByteArray_Resize(last, size + n) < 0:
                    raise MemoryError()
                memcpy(PyByteArray_AS_STRING(last) + size, data, <size_t>n)
                return 0
    chunks.append(PyByteArray_FromStringAndSize(data, n))
    return 0


cdef inline bytes _take_piece(object chunks):
    """The oldest piece of ``chunks`` (not empty), as bytes."""
    cdef object piece = chunks.popleft()
    if type(piece) is bytes:
        return <bytes>piece
    return bytes(piece)


cdef object _ssl_object(object transport):
    """The transport's TLS object, or None (cleartext, or a transport that
    has no ``get_extra_info``, such as a test's)."""
    get = getattr(transport, "get_extra_info", None)
    return get("ssl_object") if get is not None else None


cdef void _abort(object transport):
    """Drop the connection now; a transport without ``abort`` is closed."""
    try:
        transport.abort()
    except NotImplementedError:
        if not transport.is_closing():
            transport.close()


@cython.final
cdef class Deadline(Ticked):
    """One request's deadlines, compared by the loop's tick.

    - ``at``: loop time when the whole exchange must be over (0: none).
    - ``connect_at``: loop time when the connection being opened must be
      ready (0: not connecting).
    - ``idle``: the longest gap, in seconds, while a wait is open (0: none),
      measured from the loop time of the last progress. A gap is cut when
      it passed, or at the byte that ends it. The clock is read on progress
      only when ``idle`` is set.

    The loop's tick compares them once a second. A deadline that falls
    before the next tick gets a timer of its own (``loop.call_at``) when
    the tick (or a wait, for ``idle``) sees it coming, so every deadline
    fires on time, and a long one costs no timer until its last second.

    When one passes, ``fired`` says which. A waiting ``task`` (set only
    while the request waits) is cancelled, and the waiting code turns that
    into ``TimeoutError``. With no task waiting (a response nobody reads),
    ``on_expire()`` runs instead: it ends the connection and takes this
    deadline off the tick.
    """

    cdef public double at
    cdef double _connect_at
    cdef public double idle
    cdef double _last
    cdef object _time
    cdef public object task
    cdef public int fired
    cdef public object on_expire
    # False while connecting or waiting for a pool slot: no bytes are due,
    # so the idle timeout does not run (connect_timeout and ``at`` do).
    cdef public bint idle_on
    # A response handed out whose body nobody started to read ends
    # (FIRED_UNREAD) this many seconds after the first tick that saw it
    # unread (0: off): ``on_expire`` closes its HTTP/1.1 connection, or
    # resets its HTTP/2 stream.
    cdef double _unread_after
    cdef double _unread_at
    # The timer for a deadline before the next tick (None: the tick will
    # do), the loop time it fires at, and the next tick's loop time (0: not
    # watched).
    cdef object _loop
    cdef object _timer
    cdef double _timer_at
    cdef double _next_tick

    def __init__(self, double at=0.0, double idle=0.0, object loop=None):
        self.at = at
        self._connect_at = 0.0
        self.idle = idle
        self._last = 0.0
        self._loop = loop
        self._timer = None
        self._timer_at = 0.0
        self._next_tick = 0.0
        self._time = loop.time if loop is not None else None
        self.task = None
        self.fired = FIRED_NONE
        self.on_expire = None
        self.idle_on = True
        self._unread_after = 0.0
        self._unread_at = 0.0

    @property
    def connect_at(self):
        return self._connect_at

    @connect_at.setter
    def connect_at(self, double value):
        self._connect_at = value
        if value > 0.0:
            self._arm_due()

    @property
    def unread_after(self):
        return self._unread_after

    @unread_after.setter
    def unread_after(self, double value):
        self._unread_after = value
        self._unread_at = 0.0

    cdef void tick(self, double now):
        cdef int kind
        if self.fired != FIRED_NONE:
            return
        if self._unread_after > 0.0 and self.task is None:
            if self._unread_at == 0.0:
                self._unread_at = now + self._unread_after
            elif now >= self._unread_at:
                self._unread_after = 0.0
                self._fire(FIRED_UNREAD)
                return
        if self.at > 0.0 and now >= self.at:
            kind = FIRED_EXCHANGE
        elif self._connect_at > 0.0 and now >= self._connect_at:
            kind = FIRED_CONNECT
        elif (
            self.idle > 0.0
            and self.idle_on
            and self.task is not None
            and self._last > 0.0
            and now >= self._last + self.idle  # the sum ``_due_at`` arms a timer at
        ):
            kind = FIRED_IDLE
        else:
            return
        self._fire(kind)

    cdef void due(self, double next_tick):
        self._next_tick = next_tick
        self._arm_due()

    cdef void unwatched(self):
        self._next_tick = 0.0
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    cdef double _due_at(self):
        """The loop time of the nearest deadline that can fire (0: none)."""
        cdef double when = 0.0
        if self.at > 0.0:
            when = self.at
        if self._connect_at > 0.0 and (when == 0.0 or self._connect_at < when):
            when = self._connect_at
        if (
            self.idle > 0.0
            and self.idle_on
            and self.task is not None
            and self._last > 0.0
            and (when == 0.0 or self._last + self.idle < when)
        ):
            when = self._last + self.idle
        return when

    cdef void _arm_due(self, double after=0.0):
        """Arm a timer for a deadline that falls before the next tick (and
        after ``after``: a timer never re-arms for the moment it ran at)."""
        cdef double when
        if self.fired != FIRED_NONE or self._loop is None or self._next_tick == 0.0:
            return
        when = self._due_at()
        if when == 0.0 or when >= self._next_tick or when <= after:
            return
        if self._timer is not None:
            if self._timer_at <= when:
                return
            self._timer.cancel()
        self._timer_at = when
        self._timer = self._loop.call_at(when, self._on_timer)

    def _on_timer(self):
        cdef double now = self._time()
        self._timer = None
        if now < self._timer_at:
            # asyncio runs a timer up to one clock resolution early.
            now = self._timer_at
        self.tick(now)
        self._arm_due(now)  # progress moved the idle gap: its new end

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
            self._arm_due()


@cython.final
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
    # Bytes of the current response fed so far, and the extension bytes
    # of the chunk-size line being read.
    cdef Py_ssize_t _fed
    cdef Py_ssize_t _line_ext
    cdef bytearray _field
    cdef bytearray _value
    cdef bint _in_value
    cdef list _pairs
    cdef list _te
    cdef object _chunks
    cdef object _waiter
    cdef bint _reading_paused
    cdef bint _writing_paused
    cdef object _drain
    # Pool bookkeeping (the network transport; ``AppTransport`` leaves them).
    cdef bint _pooled
    cdef bint _no_reuse
    # Over TLS, a body that ends with the connection is complete only after
    # the server's close_notify.
    cdef bint _tls
    cdef bint _close_notify
    cdef Py_ssize_t _lead      # CR and LF bytes skipped before the status line
    cdef double _close_at
    cdef public double idle_close_after
    cdef public object on_lost
    cdef public object pool_key
    cdef public Deadline deadline

    def __cinit__(self):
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
        self._chunks = _new_deque()
        self._waiter = None
        self._drain = None
        self._field = bytearray()
        self._value = bytearray()
        self._pairs = []
        self._pooled = False
        self._no_reuse = False
        self._tls = False
        self._close_notify = False
        self._close_at = 0.0
        self.idle_close_after = 0.0
        self.on_lost = None
        self.pool_key = None
        self.deadline = None
        self._clear_response()

    # -- the tick (pooled connections) ------------------------------------

    cdef void tick(self, double now):
        # A response nobody reads is ended by its ``Deadline``
        # (``unread_after``), on both protocols; this is the pool's timer.
        if not self._pooled or self.idle_close_after <= 0.0:
            return
        if self._close_at == 0.0:
            self._close_at = now + self.idle_close_after
        elif now >= self._close_at:
            self._pooled = False
            self.close()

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
        self._lead = 0
        self._line_ext = 0
        self._in_value = False
        del self._field[:]
        del self._value[:]
        self._pairs = []
        self._te = []
        self._chunks.clear()

    # -- asyncio protocol ---------------------------------------------------

    @property
    def loop(self):
        """The event loop this connection belongs to."""
        return self._loop

    def connection_made(self, transport):
        self.transport = transport
        self._tls = _ssl_object(transport) is not None

    def data_received(self, data):
        cdef bytes raw = <bytes>data if type(data) is bytes else bytes(data)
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
            # Bytes nobody asked for: this connection can carry no more. A
            # pooled one closes now, so no request is written to it.
            self._stray = True
            if self._pooled:
                self._pooled = False
                self.close()
            return
        if self._fed == 0:
            # CR and LF before the status line are skipped, as RFC 9112
            # section 2.2 asks of a robust reader (a server that ends a body
            # with an extra CRLF, which came after the next request was
            # written). A bounded number: past it, the response fails. Any
            # other byte goes to the parser, which refuses it.
            while offset < n and (base[offset] == 13 or base[offset] == 10):
                offset += 1
            self._lead += offset
            if self._lead > MAX_LEADING_LINE_ENDS:
                self.failure = (
                    f"More than {MAX_LEADING_LINE_ENDS} line-end bytes before "
                    "the response status line"
                )
                self._fail()
                return
            if offset == n:
                return  # nothing of the response yet
        err = llhttp_execute(self._parser, base + offset, <size_t>(n - offset))
        self._fed += n
        if err == HPE_PAUSED:
            # The response ended (the only pause). Any byte after it is a
            # byte nobody asked for, in this piece as in a later one (llhttp
            # itself would skip a CR or LF here without a word).
            if llhttp_get_error_pos(self._parser) < base + n:
                self._stray = True
            return
        if err == HPE_OK:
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
        return f"The extensions of a chunk-size line are longer than {MAX_CHUNK_LINE} bytes"

    def eof_received(self):
        if self._tls:
            self._close_notify = self._read_to_close_notify()
        self._end_of_input()
        return False

    cdef bint _read_to_close_notify(self):
        """Over TLS, whether the end of input was the server's ``close_notify``.

        The TLS layer reports a bare TCP close as the end of input too. The
        TLS object tells them apart: after ``close_notify`` a read returns
        ``b""``, after a bare close it raises (no more bytes, no close). On
        uvloop a bare close never reaches ``eof_received``, only
        ``connection_lost``, so ``_close_notify`` stays False there too.
        Bytes the TLS object still holds go to the parser first.
        """
        cdef object tls = _ssl_object(self.transport)
        cdef object chunk
        if tls is None:
            return False
        while self._state != ST_FAILED:
            try:
                chunk = tls.read(65536)
            except Exception:  # ssl.SSLWantReadError: closed without close_notify
                return False
            if not chunk:
                return True
            self.data_received(chunk)
        return False

    def connection_lost(self, exc):
        cdef object on_lost
        self.closed = True
        self._pooled = False
        if exc is not None and self._state == ST_BODY:
            # Lost, not closed: a body that ends where the connection ends
            # (no length, not chunked) was cut, not finished.
            self.failure = f"The connection was lost in the middle of the response body: {exc}"
            self._fail()
        else:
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
            if self._tls and not self._close_notify:
                # Only a verified close ends a body that ends with the
                # connection: anyone on the path can close TCP and cut it.
                self.failure = (
                    "The server closed its TLS connection without close_notify "
                    "before the response body was framed to its end; the body "
                    "may be cut short"
                )
                self._fail()
                return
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
        cdef object drain = self._drain
        if waiter is not None:
            self._waiter = None
            if not waiter.done():
                waiter.set_result(None)
        if drain is not None and not drain.done():
            # A streamed upload waiting for the socket wakes too: the
            # response may say the rest of the body is not wanted.
            drain.set_result(None)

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
        self._line_ext = 0  # the line ended; the next one counts afresh
        return 0

    cdef int _on_chunk_extension(self, size_t n) noexcept:
        # The size itself needs no bound: llhttp refuses one that overflows,
        # and leading zeros hold no memory (as a body, they end with the
        # exchange deadline).
        self._line_ext += <Py_ssize_t>n
        if self._line_ext > MAX_CHUNK_LINE:
            self.failure = self._chunk_line_failure()
            return -1
        return 0

    cdef int _on_header_field(self, const char* at, size_t n) noexcept:
        if self._over_limit(n + 4):
            return -1
        if self._state != ST_HEAD:
            return 0
        try:
            if self._in_value:
                self._commit_pair()
            _ba_append_raw(self._field, at, <Py_ssize_t>n)
        except MemoryError:
            self.failure = "Out of memory while reading response headers"
            return -1
        return 0

    cdef int _on_header_value(self, const char* at, size_t n) noexcept:
        if self._over_limit(n):
            return -1
        if self._state != ST_HEAD:
            return 0
        self._in_value = True
        try:
            _ba_append_raw(self._value, at, <Py_ssize_t>n)
        except MemoryError:
            self.failure = "Out of memory while reading response headers"
            return -1
        return 0

    cdef int _on_header_value_complete(self) noexcept:
        if self._state != ST_HEAD:
            return 0
        try:
            self._commit_pair()
        except MemoryError:
            self.failure = "Out of memory while reading response headers"
            return -1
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
            # A 1xx ends at its header section (RFC 9110 section 15.2),
            # whatever length it declares.
            return 1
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
        return 0

    cdef int _on_body(self, const char* at, size_t n) noexcept:
        if self._interim:
            return 0
        try:
            _keep_piece(self._chunks, at, <Py_ssize_t>n)
        except MemoryError:
            self.failure = "Out of memory while reading response body"
            return -1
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
        self._state = ST_DONE
        self._wake()
        # Stop here, so the bytes after the response are seen, not parsed.
        return HPE_PAUSED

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
        bytes body=None,
        bint chunked=False,
        bint head=False,
        bint host_as_header=False,
        bint absolute=False,
        bint sized=False,
    ):
        """Write a request head (and a bytes body) after checking every byte.

        ``body`` bytes go out with ``Content-Length``; ``chunked`` sends
        ``Transfer-Encoding: chunked`` and the body follows through
        ``send_chunk`` / ``end_chunks``; neither sends no body. ``sized``
        (with ``chunked``) streams a body of the length the caller's own
        ``content-length`` header declares: no chunked framing, and the body
        follows through ``send_body``, which the caller keeps to that length. Raises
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
        if sized and not chunked:
            raise ValueError("sized=True is for a streamed body (chunked=True).")
        _check_fields(method, headers, sized)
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
            # Stored as b"name: " and b"value\r\n" (checked above).
            out += wire
            out += line
        if chunked:
            if not sized:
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

    def send_body(self, bytes data not None):
        """Write bytes of a body whose length the head declared (no framing)."""
        if PyBytes_GET_SIZE(data) == 0 or self.transport is None or self.transport.is_closing():
            return
        self.transport.write(data)

    def end_chunks(self):
        """Write the last chunk."""
        if self.transport is not None and not self.transport.is_closing():
            self.transport.write(b"0\r\n\r\n")

    def drain_waiter(self):
        """A future to await before writing more, or None when writing is open.

        It also resolves on the next progress of the response (the head, body
        bytes, the end, a failure), so an upload can stop when the server
        answered early; check again before writing.
        """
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
        if not self._chunks:
            return None
        chunk = _take_piece(self._chunks)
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


# ---------------------------------------------------------------- HTTP/2 ----
#
# ``H2Connection`` is one HTTP/2 client connection on nghttp2's client
# session; ``H2Stream`` is one request on it. Like ``ClientProtocol`` it is
# an asyncio protocol that needs only ``write``, ``close``, ``abort`` and
# ``is_closing`` from its transport, so it runs over TCP, TLS, a proxy
# tunnel, or the in-memory pair.
#
# Flow control: every stream advertises H2_STREAM_WINDOW and the connection
# H2_CONN_WINDOW. Body bytes are acknowledged (WINDOW_UPDATE), for the
# stream and for the connection, only as the reader takes them (or as they
# are dropped, for a stream that was reset). So a stream nobody reads stops
# the server at its 1 MiB window, and one connection never holds more than
# its 16 MiB window unread, however many streams it carries: a stalled
# stream starves the others only when the caller holds more than 16 MiB
# unread on that connection.

from stario_cython.nghttp2 cimport (
    NGHTTP2_CANCEL,
    NGHTTP2_DATA,
    NGHTTP2_DATA_FLAG_EOF,
    NGHTTP2_ERR_CALLBACK_FAILURE,
    NGHTTP2_ERR_DEFERRED,
    NGHTTP2_ERR_STREAM_ID_NOT_AVAILABLE,
    NGHTTP2_ERR_TEMPORAL_CALLBACK_FAILURE,
    NGHTTP2_FLAG_ACK,
    NGHTTP2_FLAG_END_STREAM,
    NGHTTP2_FLAG_NONE,
    NGHTTP2_GOAWAY,
    NGHTTP2_HEADERS,
    NGHTTP2_NO_ERROR,
    NGHTTP2_PING,
    NGHTTP2_PROTOCOL_ERROR,
    NGHTTP2_PUSH_PROMISE,
    NGHTTP2_REFUSED_STREAM,
    NGHTTP2_RST_STREAM,
    NGHTTP2_SETTINGS,
    NGHTTP2_SETTINGS_ENABLE_PUSH,
    NGHTTP2_SETTINGS_HEADER_TABLE_SIZE,
    NGHTTP2_SETTINGS_INITIAL_WINDOW_SIZE,
    NGHTTP2_SETTINGS_MAX_CONCURRENT_STREAMS,
    NGHTTP2_SETTINGS_MAX_HEADER_LIST_SIZE,
    NGHTTP2_SETTINGS_NO_RFC7540_PRIORITIES,
    nghttp2_data_provider,
    nghttp2_data_source,
    nghttp2_frame,
    nghttp2_nv,
    nghttp2_option,
    nghttp2_option_del,
    nghttp2_option_new,
    nghttp2_option_set_max_continuations,
    nghttp2_option_set_max_outbound_ack,
    nghttp2_option_set_max_settings,
    nghttp2_option_set_no_auto_window_update,
    nghttp2_session,
    nghttp2_session_callbacks,
    nghttp2_session_callbacks_del,
    nghttp2_session_callbacks_new,
    nghttp2_session_callbacks_set_error_callback2,
    nghttp2_session_callbacks_set_on_begin_headers_callback,
    nghttp2_session_callbacks_set_on_data_chunk_recv_callback,
    nghttp2_session_callbacks_set_on_frame_not_send_callback,
    nghttp2_session_callbacks_set_on_frame_recv_callback,
    nghttp2_session_callbacks_set_on_frame_send_callback,
    nghttp2_session_callbacks_set_on_header_callback,
    nghttp2_session_callbacks_set_on_stream_close_callback,
    nghttp2_session_check_request_allowed,
    nghttp2_session_client_new2,
    nghttp2_session_consume_connection,
    nghttp2_session_consume_stream,
    nghttp2_session_del,
    nghttp2_session_get_remote_settings,
    nghttp2_session_get_stream_user_data,
    nghttp2_session_mem_recv,
    nghttp2_session_mem_send,
    nghttp2_session_resume_data,
    nghttp2_session_set_local_window_size,
    nghttp2_session_terminate_session,
    nghttp2_session_want_read,
    nghttp2_session_want_write,
    nghttp2_settings_entry,
    nghttp2_strerror,
    nghttp2_submit_ping,
    nghttp2_submit_request,
    nghttp2_submit_rst_stream,
    nghttp2_submit_settings,
    ssize_t,
)

cdef enum:
    # Per-stream receive window: a large body is not throttled, and a stream
    # nobody reads holds at most this many bytes.
    H2_STREAM_WINDOW = 1024 * 1024
    H2_CONN_WINDOW = 16 * 1024 * 1024
    # A streamed upload waits while more than this is queued and unsent on
    # its stream (the server's window, or a full socket), until below LOW.
    H2_SEND_HIGH = 256 * 1024
    H2_SEND_LOW = 64 * 1024
    # One write of queued frames holds at most about this much.
    H2_FLUSH_PIECE = 64 * 1024
    # The HPACK size of a header field (RFC 9113 section 6.5.2).
    H2_FIELD_OVERHEAD = 32
    H2_HEADER_TABLE = 4096
    # nghttp2's limit on queued SETTINGS / PING acknowledgements; a peer that
    # floods them while not reading ours fails the connection.
    H2_MAX_OUTBOUND_ACK = 1000
    H2_MAX_SETTINGS = 32
    NV_NO_INDEX = 1

_H2_CODES = {
    0: "NO_ERROR", 1: "PROTOCOL_ERROR", 2: "INTERNAL_ERROR",
    3: "FLOW_CONTROL_ERROR", 4: "SETTINGS_TIMEOUT", 5: "STREAM_CLOSED",
    6: "FRAME_SIZE_ERROR", 7: "REFUSED_STREAM", 8: "CANCEL",
    9: "COMPRESSION_ERROR", 10: "CONNECT_ERROR", 11: "ENHANCE_YOUR_CALM",
    12: "INADEQUATE_SECURITY", 13: "HTTP_1_1_REQUIRED",
}


cdef inline bint _h2_dropped(bytes name, bytes value):
    """A connection-specific field: no meaning in HTTP/2 (RFC 9113 section
    8.2.2), so it is left out instead of failing the stream. Compared with
    constants (immortal), not looked up in a module-level set."""
    return (
        name == b"connection"
        or name == b"keep-alive"
        or name == b"proxy-connection"
        or name == b"upgrade"
        or (name == b"te" and value.strip().lower() != b"trailers")
    )


def h2_error_name(uint32_t code):
    """The name of an HTTP/2 error code, e.g. 8 -> 'CANCEL'."""
    return _H2_CODES.get(code, f"0x{code:x}")


cdef object _lib_error(int code):
    cdef const char* text = nghttp2_strerror(code)
    return text[:strlen(text)].decode("latin-1") if text != NULL else str(code)


cdef inline H2Stream _stream_of(nghttp2_session* session, int32_t stream_id):
    cdef void* ptr = nghttp2_session_get_stream_user_data(session, stream_id)
    if ptr == NULL:
        return None
    return <H2Stream>ptr


cdef int _h2_begin_headers(
    nghttp2_session* session, const nghttp2_frame* frame, void* user_data
) noexcept:
    cdef H2Stream stream
    try:
        # Push is off (SETTINGS_ENABLE_PUSH 0): nghttp2 itself resets a
        # stream promised before the server had our SETTINGS, and fails the
        # connection for one promised after.
        if frame.hd.type == NGHTTP2_HEADERS:
            stream = _stream_of(session, frame.hd.stream_id)
            if stream is not None:
                stream._begin_block()
        return 0
    except BaseException:
        return NGHTTP2_ERR_CALLBACK_FAILURE


cdef int _h2_header(
    nghttp2_session* session,
    const nghttp2_frame* frame,
    const uint8_t* name,
    size_t namelen,
    const uint8_t* value,
    size_t valuelen,
    uint8_t flags,
    void* user_data,
) noexcept:
    cdef H2Stream stream
    if frame.hd.type != NGHTTP2_HEADERS:
        return 0  # a PUSH_PROMISE's request headers: refused above
    try:
        stream = _stream_of(session, frame.hd.stream_id)
        if stream is None:
            return 0
        return stream._on_header(name, namelen, value, valuelen)
    except BaseException:
        return NGHTTP2_ERR_TEMPORAL_CALLBACK_FAILURE


cdef int _h2_frame_recv(
    nghttp2_session* session, const nghttp2_frame* frame, void* user_data
) noexcept:
    cdef H2Connection conn = <H2Connection>user_data
    cdef H2Stream stream
    cdef uint8_t ftype = frame.hd.type
    try:
        if ftype == NGHTTP2_HEADERS or ftype == NGHTTP2_DATA:
            stream = _stream_of(session, frame.hd.stream_id)
            if stream is None:
                return 0
            if ftype == NGHTTP2_HEADERS and stream._end_block() != 0:
                return 0
            if frame.hd.flags & NGHTTP2_FLAG_END_STREAM:
                stream._on_end()
        elif ftype == NGHTTP2_GOAWAY:
            conn._on_goaway(
                frame.goaway.last_stream_id,
                frame.goaway.error_code,
                PyBytes_FromStringAndSize(
                    <const char*>frame.goaway.opaque_data,
                    <Py_ssize_t>min(frame.goaway.opaque_data_len, 256),
                ) if frame.goaway.opaque_data != NULL else b"",
            )
        elif ftype == NGHTTP2_SETTINGS and not (frame.hd.flags & NGHTTP2_FLAG_ACK):
            conn._on_settings()
        elif ftype == NGHTTP2_PING and (frame.hd.flags & NGHTTP2_FLAG_ACK):
            conn._ping_out = False
        return 0
    except BaseException:
        return NGHTTP2_ERR_CALLBACK_FAILURE


cdef int _h2_data_chunk(
    nghttp2_session* session,
    uint8_t flags,
    int32_t stream_id,
    const uint8_t* data,
    size_t length,
    void* user_data,
) noexcept:
    cdef H2Stream stream
    try:
        stream = _stream_of(session, stream_id)
        if stream is None or not stream._on_data(data, length):
            # Nobody will read these bytes: the connection window gets them back now.
            nghttp2_session_consume_connection(session, length)
        return 0
    except BaseException:
        return NGHTTP2_ERR_TEMPORAL_CALLBACK_FAILURE


cdef int _h2_stream_close(
    nghttp2_session* session, int32_t stream_id, uint32_t error_code, void* user_data
) noexcept:
    cdef H2Stream stream
    try:
        stream = _stream_of(session, stream_id)
        if stream is not None:
            (<H2Connection>user_data)._on_stream_close(stream, error_code)
        return 0
    except BaseException:
        return NGHTTP2_ERR_CALLBACK_FAILURE


cdef int _h2_frame_send(
    nghttp2_session* session, const nghttp2_frame* frame, void* user_data
) noexcept:
    cdef H2Connection conn = <H2Connection>user_data
    cdef H2Stream stream
    cdef uint8_t ftype = frame.hd.type
    try:
        if ftype == NGHTTP2_RST_STREAM:
            stream = _stream_of(session, frame.hd.stream_id)
            if stream is not None and not stream.reset_sent and stream.failure is None:
                # nghttp2 reset it: the response broke HTTP/2 on this stream.
                stream.failure = (
                    f"The response broke HTTP/2 "
                    f"({h2_error_name(frame.rst_stream.error_code)}); the client "
                    f"reset the stream"
                    + (f": {conn._last_error}" if conn._last_error else "")
                )
                conn._last_error = None
        elif ftype == NGHTTP2_GOAWAY and frame.goaway.error_code != NGHTTP2_NO_ERROR:
            # This client ended the connection: no new stream goes here, so
            # the pool passes it over before its transport has closed.
            conn._no_new = True
            if conn.failure is None:
                conn.failure = (
                    f"HTTP/2 connection error: the server broke the protocol "
                    f"({h2_error_name(frame.goaway.error_code)})"
                    + (
                        f": {conn._last_error}" if conn._last_error else (
                            ": " + (<const char*>frame.goaway.opaque_data)[:frame.goaway.opaque_data_len].decode("latin-1")
                            if frame.goaway.opaque_data != NULL and frame.goaway.opaque_data_len else ""
                        )
                    )
                )
        return 0
    except BaseException:
        return NGHTTP2_ERR_CALLBACK_FAILURE


cdef int _h2_not_sent(
    nghttp2_session* session, const nghttp2_frame* frame, int lib_error_code, void* user_data
) noexcept:
    cdef H2Stream stream
    try:
        if frame.hd.type == NGHTTP2_HEADERS:
            stream = _stream_of(session, frame.hd.stream_id)
            if stream is not None:
                # Never on the wire (GOAWAY came first, or no stream id left):
                # the server cannot have processed it.
                stream._not_sent = True
        return 0
    except BaseException:
        return NGHTTP2_ERR_CALLBACK_FAILURE


cdef int _h2_error(
    nghttp2_session* session, int lib_error_code, const char* msg, size_t n, void* user_data
) noexcept:
    try:
        (<H2Connection>user_data)._last_error = msg[:n].decode("latin-1")
    except BaseException:
        pass
    return 0


cdef ssize_t _h2_read_body(
    nghttp2_session* session,
    int32_t stream_id,
    uint8_t* buf,
    size_t length,
    uint32_t* data_flags,
    nghttp2_data_source* source,
    void* user_data,
) noexcept:
    if source == NULL or source.ptr == NULL:
        return NGHTTP2_ERR_CALLBACK_FAILURE
    try:
        return (<H2Stream>source.ptr)._read_body(buf, length, data_flags)
    except BaseException:
        return NGHTTP2_ERR_CALLBACK_FAILURE


@cython.final
cdef class H2Stream:
    """One request on an ``H2Connection``: its response, as ``ClientProtocol`` reads one.

    ``wait()`` resolves on the next progress, ``read()`` takes buffered body
    bytes (and acknowledges them to the server), ``head_ready``, ``done``
    (the response ended), ``failure`` and ``closed`` (the stream is gone)
    say where it is. ``retry`` is True when the server did not process the
    request (``REFUSED_STREAM``, above a ``GOAWAY``'s last stream id, or never
    sent), so it may be sent again whatever its method.
    """

    cdef readonly H2Connection connection
    cdef readonly int stream_id
    cdef readonly int status_code
    cdef readonly object headers
    cdef readonly object failure
    cdef readonly bint closed
    cdef readonly bint done
    cdef readonly bint retry
    cdef readonly bint received
    cdef Py_ssize_t _moved_seq
    cdef readonly bint reset_sent
    cdef readonly Py_ssize_t buffered
    cdef readonly uint32_t error_code
    cdef public Deadline deadline
    cdef object _chunks
    cdef object _waiter
    cdef list _pairs
    cdef Py_ssize_t _header_bytes
    cdef int _status
    cdef int _interims
    cdef bint _trailers
    cdef bint _not_sent
    # The request body: bytes, or a streamed body fed by ``send``.
    cdef bytes _body
    cdef Py_ssize_t _body_off
    cdef object _out
    cdef Py_ssize_t _out_off
    cdef readonly Py_ssize_t send_pending
    cdef bint _out_end
    cdef bint _deferred
    cdef object _drain

    def __cinit__(self):
        self._chunks = _new_deque()
        self._pairs = []
        self.stream_id = -1

    @property
    def http_version(self):
        return "HTTP/2"

    @property
    def head_ready(self):
        return self.headers is not None

    # -- receiving (called from nghttp2's callbacks) ---------------------------

    cdef inline void _moved(self):
        """Bytes of this stream arrived: progress, once per piece the
        connection received (not per header field or DATA frame; each call
        reads the loop's clock when an idle timeout is set)."""
        cdef Py_ssize_t seq = self.connection._recv_seq
        if self._moved_seq != seq:
            self._moved_seq = seq
            if self.deadline is not None:
                self.deadline._progress()

    cdef void _begin_block(self):
        if self.headers is not None:
            # Trailers: read (and bounded) but dropped.
            self._trailers = True
            self._header_bytes = 0

    cdef int _on_header(self, const uint8_t* name, size_t nlen, const uint8_t* value, size_t vlen):
        cdef Py_ssize_t limit = self.connection._max_header_bytes
        cdef Py_ssize_t add
        cdef int status = 0
        cdef size_t i
        self.received = True
        self._moved()
        if (
            nlen > <size_t>(PY_SSIZE_T_MAX - H2_FIELD_OVERHEAD)
            or vlen > <size_t>(PY_SSIZE_T_MAX - H2_FIELD_OVERHEAD) - nlen
        ):
            self.failure = (
                f"The response {'trailers are' if self._trailers else 'head is'} larger "
                f"than max_header_bytes ({limit} bytes, counted as decoded, with "
                f"{H2_FIELD_OVERHEAD} bytes per field)"
            )
            return NGHTTP2_ERR_TEMPORAL_CALLBACK_FAILURE
        add = <Py_ssize_t>nlen + <Py_ssize_t>vlen + H2_FIELD_OVERHEAD
        if add > limit - self._header_bytes:
            self.failure = (
                f"The response {'trailers are' if self._trailers else 'head is'} larger "
                f"than max_header_bytes ({limit} bytes, counted as decoded, with "
                f"{H2_FIELD_OVERHEAD} bytes per field)"
            )
            return NGHTTP2_ERR_TEMPORAL_CALLBACK_FAILURE
        self._header_bytes += add
        if self._trailers:
            return 0
        if nlen > 0 and name[0] == 58:  # b":"
            if nlen == 7 and vlen == 3 and memcmp_status(name):
                for i in range(3):
                    if value[i] < 48 or value[i] > 57:
                        self.failure = "The response :status is not a 3-digit number"
                        return NGHTTP2_ERR_TEMPORAL_CALLBACK_FAILURE
                    status = status * 10 + (value[i] - 48)
                self._status = status
            return 0
        if nlen > MAX_NAME:
            self.failure = f"A response header name is longer than {MAX_NAME} bytes"
            return NGHTTP2_ERR_TEMPORAL_CALLBACK_FAILURE
        self._pairs.append((
            PyBytes_FromStringAndSize(<const char*>name, <Py_ssize_t>nlen),
            PyBytes_FromStringAndSize(<const char*>value, <Py_ssize_t>vlen),
        ))
        return 0

    cdef int _end_block(self):
        """A header block ended: an interim head, the final head, or trailers."""
        cdef Headers headers
        cdef int status = self._status
        if self._trailers or self.headers is not None:
            return 0
        if status == 101:
            self.failure = "The server switched protocols (101), which HTTP/2 forbids"
            self.connection._reset(self, NGHTTP2_PROTOCOL_ERROR)
            return -1
        if 100 <= status < 200:
            self._interims += 1
            self._pairs = []
            self._status = 0
            if self._interims > MAX_INTERIM:
                self.failure = f"More than {MAX_INTERIM} interim (1xx) responses before the final one"
                self.connection._reset(self, NGHTTP2_PROTOCOL_ERROR)
                return -1
            return 0
        if status < 200:
            self.failure = f"The response status {status} is not valid"
            self.connection._reset(self, NGHTTP2_PROTOCOL_ERROR)
            return -1
        headers = Headers()
        for name, value in self._pairs:
            headers.c_add(name, value)
        self._pairs = []
        self.status_code = status
        self.headers = headers
        self._wake()
        return 0

    cdef bint _on_data(self, const uint8_t* data, size_t n):
        """Keep body bytes for the reader; False when they are dropped."""
        if n == 0:
            return False
        self.received = True
        self._moved()
        if self.closed or self.reset_sent:
            return False
        _keep_piece(self._chunks, <const char*>data, <Py_ssize_t>n)
        self.buffered += <Py_ssize_t>n
        self.connection.buffered += <Py_ssize_t>n
        self._wake()
        return True

    cdef void _discard(self):
        """Drop what is buffered and give it back to the connection window."""
        cdef H2Connection conn = self.connection
        if self.buffered and conn._session != NULL:
            nghttp2_session_consume_connection(conn._session, <size_t>self.buffered)
        conn.buffered -= self.buffered
        self.buffered = 0
        self._chunks.clear()

    cdef void _on_end(self):
        if self.headers is not None:
            self.done = True
        self._wake()

    cdef void _closed(self, uint32_t code, object why):
        cdef H2Connection conn = self.connection
        self.closed = True
        self.error_code = code
        if not self.done and self.failure is None:
            if (
                self._not_sent
                or (code == NGHTTP2_REFUSED_STREAM and not self.received)
                or (
                    conn.goaway
                    and self.stream_id > conn.goaway_last_id
                    and not self.received
                )
            ):
                self.retry = True
                if conn.goaway and self.stream_id > conn.goaway_last_id:
                    self.failure = (
                        "The server is going away (GOAWAY) and did not process "
                        "this request"
                    )
                elif self._not_sent:
                    self.failure = "The request could not be sent on this connection"
                else:
                    self.failure = (
                        "The server refused the stream (REFUSED_STREAM) before "
                        "processing the request"
                    )
            elif why is not None:
                self.failure = why
            elif self.reset_sent:
                self.failure = "This client reset the stream"
            else:
                self.failure = (
                    f"The server reset the stream ({h2_error_name(code)})"
                )
        self._wake()
        if self._drain is not None and not self._drain.done():
            self._drain.set_result(None)

    cdef void _wake(self):
        cdef object waiter = self._waiter
        cdef object drain = self._drain
        if waiter is not None:
            self._waiter = None
            if not waiter.done():
                waiter.set_result(None)
        if drain is not None and not drain.done():
            # An upload waiting for room wakes too (see ``drain_waiter``).
            drain.set_result(None)

    # -- the request body ------------------------------------------------------

    cdef Py_ssize_t _read_body(self, uint8_t* buf, size_t length, uint32_t* flags):
        cdef Py_ssize_t n
        cdef Py_ssize_t total = 0
        cdef Py_ssize_t take
        cdef bytes chunk
        if self._body is not None:
            n = PyBytes_GET_SIZE(self._body) - self._body_off
            if <size_t>n > length:
                n = <Py_ssize_t>length
            memcpy(buf, PyBytes_AS_STRING(self._body) + self._body_off, <size_t>n)
            self._body_off += n
            if self._body_off >= PyBytes_GET_SIZE(self._body):
                flags[0] |= NGHTTP2_DATA_FLAG_EOF
                self._body = None
            if n and self.deadline is not None:
                self.deadline._progress()
            return n
        if self._out is None:
            flags[0] |= NGHTTP2_DATA_FLAG_EOF
            return 0
        while <size_t>total < length and self._out:
            chunk = <bytes>self._out[0]
            take = PyBytes_GET_SIZE(chunk) - self._out_off
            if <size_t>(total + take) > length:
                take = <Py_ssize_t>length - total
            memcpy(buf + total, PyBytes_AS_STRING(chunk) + self._out_off, <size_t>take)
            total += take
            self._out_off += take
            if self._out_off >= PyBytes_GET_SIZE(chunk):
                self._out.popleft()
                self._out_off = 0
        self.send_pending -= total
        if not self._out and self._out_end:
            flags[0] |= NGHTTP2_DATA_FLAG_EOF
        elif total == 0:
            self._deferred = True
            return NGHTTP2_ERR_DEFERRED
        if self.send_pending <= H2_SEND_LOW and self._drain is not None and not self._drain.done():
            self._drain.set_result(None)
        if total and self.deadline is not None:
            self.deadline._progress()
        return total

    def send(self, bytes data not None):
        """Queue one piece of a streamed request body (an empty one does nothing)."""
        if PyBytes_GET_SIZE(data) == 0 or self.closed or self._out_end:
            return
        self._out.append(data)
        self.send_pending += PyBytes_GET_SIZE(data)
        self._resume()

    def end_body(self):
        """The streamed request body is complete (END_STREAM after what is queued)."""
        if self._out is None or self._out_end or self.closed:
            return
        self._out_end = True
        self._resume()

    def stop_body(self):
        """Queue no more of the streamed request body: the server answered.

        What is queued and unsent is dropped. No END_STREAM is sent (the body
        is not complete); the stream stays open for the response, and
        ``reset(no_error=True)`` ends it once the response is read
        (RFC 9113 section 8.1).
        """
        if self._out is not None:
            self._out.clear()
            self._out_off = 0
            self.send_pending = 0
        if self._drain is not None and not self._drain.done():
            self._drain.set_result(None)

    cdef void _resume(self):
        cdef H2Connection conn = self.connection
        if self._deferred and conn._session != NULL and not self.closed:
            self._deferred = False
            nghttp2_session_resume_data(conn._session, self.stream_id)
        conn._flush()

    def drain_waiter(self):
        """A future to await before queueing more body, or None while there is room.

        It also resolves on the next progress of the response, so an upload
        can stop when the server answered early; check again before queueing.
        """
        if self.send_pending <= H2_SEND_HIGH or self.closed:
            return None
        if self._drain is None or self._drain.done():
            self._drain = self.connection._loop.create_future()
        return self._drain

    # -- reading ---------------------------------------------------------------

    def wait(self):
        """A future that resolves on the next progress of the response."""
        if self._waiter is None or self._waiter.done():
            self._waiter = self.connection._loop.create_future()
        return self._waiter

    def read(self):
        """The next buffered body bytes (acknowledged to the server), or None."""
        cdef bytes chunk
        cdef H2Connection conn
        if not self._chunks:
            return None
        chunk = _take_piece(self._chunks)
        self.buffered -= PyBytes_GET_SIZE(chunk)
        conn = self.connection
        conn.buffered -= PyBytes_GET_SIZE(chunk)
        if conn._session != NULL:
            nghttp2_session_consume_connection(conn._session, <size_t>PyBytes_GET_SIZE(chunk))
            if not self.closed:
                nghttp2_session_consume_stream(
                    conn._session, self.stream_id, <size_t>PyBytes_GET_SIZE(chunk)
                )
            conn._flush()
        return chunk

    def reset(self, bint no_error=False):
        """End this stream now (RST_STREAM CANCEL) and drop what it buffered;
        the connection stays in use.

        ``no_error``: RST_STREAM NO_ERROR instead, for a response read to its
        end while the request body was still open (RFC 9113 section 8.1).
        """
        self._discard()
        self.connection._reset(self, NGHTTP2_NO_ERROR if no_error else NGHTTP2_CANCEL)
        self.connection._flush()

    def __repr__(self):
        return f"<H2Stream {self.stream_id} status={self.status_code} done={self.done} closed={self.closed}>"


cdef inline bint memcmp_status(const uint8_t* name) noexcept:
    return (
        name[1] == 115 and name[2] == 116 and name[3] == 97
        and name[4] == 116 and name[5] == 117 and name[6] == 115
    )  # b"status"


@cython.final
cdef class H2Connection(Ticked):
    """One HTTP/2 client connection: many ``H2Stream`` requests at once.

    ``submit`` opens a stream; ``can_take`` says whether another may open
    (no ``GOAWAY``, not draining, under the server's
    ``MAX_CONCURRENT_STREAMS``). The loop's tick pings a connection with open
    streams that heard nothing for ``ping_after`` seconds and fails it when
    no answer came within ``ping_timeout``; a connection with no stream
    closes after ``idle_close_after`` seconds.
    """

    cdef nghttp2_session* _session
    cdef readonly object transport
    cdef object _loop
    cdef dict _streams
    cdef readonly bint closed
    cdef public object failure
    cdef public object _last_error
    cdef readonly bint goaway
    cdef readonly int goaway_last_id
    cdef readonly uint32_t goaway_code
    cdef readonly object goaway_debug
    cdef readonly bint settings_received
    cdef bint _in_recv
    cdef bint _in_send
    cdef bint _failing
    cdef bint _writing
    cdef bint _feeding
    cdef bint _writing_paused
    cdef object _pending_in
    cdef bytearray _send_buf
    # Counts the pieces passed to nghttp2 (see ``H2Stream._moved``).
    cdef Py_ssize_t _recv_seq
    cdef Py_ssize_t _max_header_bytes
    cdef public double ping_after
    cdef public double ping_timeout
    cdef public double idle_close_after
    # Until the server's first SETTINGS the connection is still being made:
    # it fails (``connect_failed``) when none came within this many seconds.
    cdef public double settings_timeout
    cdef double _settings_at
    cdef readonly bint connect_failed
    cdef bint _heard
    cdef double _last_heard
    cdef public bint _ping_out
    cdef double _ping_at
    cdef double _idle_since
    cdef bint _no_new
    # Body bytes received and not yet read, over all streams (at most the
    # connection window).
    cdef readonly Py_ssize_t buffered
    cdef readonly Py_ssize_t streams_opened
    cdef readonly Py_ssize_t pings_sent
    cdef public object on_lost
    cdef public object on_change
    cdef public object pool_key

    def __cinit__(self):
        self._streams = {}
        self._pending_in = _new_deque()
        self._send_buf = bytearray()

    def __dealloc__(self):
        if self._session != NULL:
            nghttp2_session_del(self._session)
            self._session = NULL

    def __init__(
        self,
        loop,
        *,
        Py_ssize_t max_header_bytes=DEFAULT_MAX_HEADER_BYTES,
        double ping_after=0.0,
        double ping_timeout=0.0,
        double idle_close_after=0.0,
        double settings_timeout=0.0,
    ):
        self._loop = loop
        self.settings_timeout = settings_timeout
        self._max_header_bytes = max_header_bytes
        self.ping_after = ping_after
        self.ping_timeout = ping_timeout
        self.idle_close_after = idle_close_after
        self.transport = None
        self.closed = False
        self.failure = None
        self._last_error = None
        self.goaway_last_id = 0x7FFFFFFF
        self.goaway_debug = b""
        self.on_lost = None
        self.on_change = None
        self.pool_key = None

    # -- asyncio protocol ----------------------------------------------------

    @property
    def loop(self):
        """The event loop this connection belongs to."""
        return self._loop

    def connection_made(self, transport):
        cdef nghttp2_session_callbacks* cbs = NULL
        cdef nghttp2_option* opt = NULL
        cdef nghttp2_settings_entry iv[6]
        cdef size_t max_cont
        cdef int rv
        self.transport = transport
        if nghttp2_session_callbacks_new(&cbs) != 0:
            raise MemoryError()
        nghttp2_session_callbacks_set_on_begin_headers_callback(cbs, _h2_begin_headers)
        nghttp2_session_callbacks_set_on_header_callback(cbs, _h2_header)
        nghttp2_session_callbacks_set_on_frame_recv_callback(cbs, _h2_frame_recv)
        nghttp2_session_callbacks_set_on_data_chunk_recv_callback(cbs, _h2_data_chunk)
        nghttp2_session_callbacks_set_on_stream_close_callback(cbs, _h2_stream_close)
        nghttp2_session_callbacks_set_on_frame_not_send_callback(cbs, _h2_not_sent)
        nghttp2_session_callbacks_set_on_frame_send_callback(cbs, _h2_frame_send)
        nghttp2_session_callbacks_set_error_callback2(cbs, _h2_error)
        if nghttp2_option_new(&opt) != 0:
            nghttp2_session_callbacks_del(cbs)
            raise MemoryError()
        nghttp2_option_set_no_auto_window_update(opt, 1)
        nghttp2_option_set_max_outbound_ack(opt, H2_MAX_OUTBOUND_ACK)
        nghttp2_option_set_max_settings(opt, H2_MAX_SETTINGS)
        # HEADERS plus CONTINUATION frames for one block, as on the server:
        # enough for max_header_bytes at 16 KiB a frame, never above 8.
        max_cont = <size_t>((self._max_header_bytes + 16383) // 16384) + 2
        if max_cont > 8:
            max_cont = 8
        nghttp2_option_set_max_continuations(opt, max_cont)
        rv = nghttp2_session_client_new2(&self._session, cbs, <void*>self, opt)
        nghttp2_option_del(opt)
        nghttp2_session_callbacks_del(cbs)
        if rv != 0:
            self._session = NULL
            raise MemoryError()
        iv[0].settings_id = NGHTTP2_SETTINGS_ENABLE_PUSH
        iv[0].value = 0
        iv[1].settings_id = NGHTTP2_SETTINGS_INITIAL_WINDOW_SIZE
        iv[1].value = <uint32_t>H2_STREAM_WINDOW
        iv[2].settings_id = NGHTTP2_SETTINGS_MAX_HEADER_LIST_SIZE
        iv[2].value = <uint32_t>self._max_header_bytes
        iv[3].settings_id = NGHTTP2_SETTINGS_HEADER_TABLE_SIZE
        iv[3].value = <uint32_t>H2_HEADER_TABLE
        iv[4].settings_id = NGHTTP2_SETTINGS_NO_RFC7540_PRIORITIES
        iv[4].value = 1
        # A client accepts no stream from the server.
        iv[5].settings_id = NGHTTP2_SETTINGS_MAX_CONCURRENT_STREAMS
        iv[5].value = 0
        nghttp2_submit_settings(self._session, NGHTTP2_FLAG_NONE, iv, 6)
        nghttp2_session_set_local_window_size(
            self._session, NGHTTP2_FLAG_NONE, 0, <int32_t>H2_CONN_WINDOW
        )
        self._heard = True
        if self.settings_timeout > 0.0:
            self._settings_at = self._loop.time() + self.settings_timeout
        self._flush()

    def data_received(self, data):
        cdef bytes raw
        if self.closed or self._session == NULL:
            return
        self._heard = True
        raw = <bytes>data if type(data) is bytes else bytes(data)
        if self._writing or self._feeding:
            # Our own write is still running (the in-memory pair answers at
            # once): take these bytes after it returns, never re-entered.
            self._pending_in.append(raw)
            return
        self._feed(raw)

    cdef void _feed(self, bytes data):
        cdef Py_ssize_t rv
        self._feeding = True
        try:
            while True:
                self._in_recv = True
                self._recv_seq += 1
                rv = nghttp2_session_mem_recv(
                    self._session,
                    <const uint8_t*>PyBytes_AS_STRING(data),
                    <size_t>PyBytes_GET_SIZE(data),
                )
                self._in_recv = False
                if rv < 0:
                    self._fail(
                        "HTTP/2 connection error: "
                        + (self._last_error or _lib_error(<int>rv))
                    )
                    return
                self._flush_now()
                if self._session == NULL or not self._pending_in:
                    return
                data = self._pending_in.popleft()
        finally:
            self._in_recv = False
            self._feeding = False

    def eof_received(self):
        return False

    def connection_lost(self, exc):
        cdef H2Stream stream
        cdef object why
        cdef object on_lost
        if self.closed and self._session == NULL:
            return
        self.closed = True
        if self.failure is None:
            if self.goaway and self.goaway_code != NGHTTP2_NO_ERROR:
                self.failure = (
                    f"The server closed the connection with GOAWAY "
                    f"({h2_error_name(self.goaway_code)})"
                    + (f": {self.goaway_debug.decode('latin-1')!r}" if self.goaway_debug else "")
                )
            elif self._last_error is not None:
                self.failure = f"The connection closed after an HTTP/2 error: {self._last_error}"
            else:
                self.failure = "The connection closed"
        why = self.failure
        for stream in list(self._streams.values()):
            stream._closed(NGHTTP2_CANCEL if stream.reset_sent else NGHTTP2_NO_ERROR, why)
        self._streams.clear()
        self._pending_in.clear()
        if self._session != NULL:
            nghttp2_session_del(self._session)
            self._session = NULL
        on_lost = self.on_lost
        if on_lost is not None:
            self.on_lost = None
            on_lost(self)

    def pause_writing(self):
        # The socket buffer is full: nghttp2 keeps what it would write (its
        # own queue of acknowledgements is bounded) until it drains.
        self._writing_paused = True

    def resume_writing(self):
        self._writing_paused = False
        self._flush()

    # -- writing ---------------------------------------------------------------

    cdef void _flush(self):
        """Send what nghttp2 queued, unless inside nghttp2 or our own write."""
        if self._in_recv or self._in_send or self._feeding:
            return
        self._flush_now()

    cdef void _flush_now(self):
        cdef const uint8_t* data = NULL
        cdef Py_ssize_t n
        cdef bytearray out = self._send_buf
        cdef Py_ssize_t out_len
        cdef bytes chunk
        cdef bint more = True
        cdef object transport = self.transport
        if self._session == NULL or transport is None or self._writing_paused:
            return
        if self._in_send:
            return
        while more:
            # At most H2_FLUSH_PIECE per write, and none once the socket is
            # full: nghttp2 then takes request body bytes (and marks
            # progress) only as the socket drains, so a large window is not
            # flushed in one write that stall_timeout cannot see move.
            more = False
            PyByteArray_Resize(out, 0)
            self._in_send = True
            try:
                while True:
                    n = nghttp2_session_mem_send(self._session, &data)
                    if n < 0:
                        self._in_send = False
                        self._fail(
                            "HTTP/2 connection error: "
                            + (self._last_error or _lib_error(<int>n)),
                            send=False,
                        )
                        return
                    if n == 0:
                        break
                    _ba_append_raw(out, <const char*>data, n)
                    if PyByteArray_GET_SIZE(out) >= H2_FLUSH_PIECE:
                        more = True
                        break
            finally:
                self._in_send = False
            out_len = PyByteArray_GET_SIZE(out)
            if out_len:
                chunk = PyBytes_FromStringAndSize(PyByteArray_AS_STRING(out), out_len)
                PyByteArray_Resize(out, 0)
                if out_len > 2 * H2_FLUSH_PIECE:
                    self._send_buf = out = bytearray()
                self._write(chunk)
            if self._session == NULL or self._writing_paused or transport.is_closing():
                return
        if (
            self._session != NULL
            and nghttp2_session_want_read(self._session) == 0
            and nghttp2_session_want_write(self._session) == 0
            and not transport.is_closing()
        ):
            # GOAWAY sent or received and no stream left: the session is over.
            transport.close()

    cdef void _write(self, bytes data):
        cdef bytes pending
        if self.transport.is_closing():
            return
        self._writing = True
        try:
            self.transport.write(data)
        finally:
            self._writing = False
        if self._pending_in and not self._feeding and self._session != NULL:
            pending = self._pending_in.popleft()
            self._feed(pending)

    cdef void _fail(self, object why, bint send=True):
        """A connection-level error: every stream on it fails with ``why``."""
        if self._failing:
            return
        self._failing = True
        if self.failure is None:
            self.failure = why
        if (
            send
            and self._session != NULL
            and self.transport is not None
            and not self.transport.is_closing()
        ):
            # nghttp2 may have queued a GOAWAY saying why: try to send it.
            self._in_send = False
            self._flush_now()
        if self.transport is not None:
            _abort(self.transport)

    # -- nghttp2 events --------------------------------------------------------

    cdef void _on_goaway(self, int32_t last_id, uint32_t code, bytes debug):
        self.goaway = True
        self.goaway_last_id = last_id
        self.goaway_code = code
        self.goaway_debug = debug
        if self.on_change is not None:
            self.on_change(self)

    cdef void _on_settings(self):
        self.settings_received = True
        if self.on_change is not None:
            self.on_change(self)

    cdef void _on_stream_close(self, H2Stream stream, uint32_t code):
        self._streams.pop(stream.stream_id, None)
        stream._closed(code, None)
        if self.on_change is not None:
            self.on_change(self)

    cdef void _reset(self, H2Stream stream, uint32_t code):
        if stream.closed or stream.reset_sent or self._session == NULL:
            return
        stream.reset_sent = True
        stream._discard()
        nghttp2_submit_rst_stream(self._session, NGHTTP2_FLAG_NONE, stream.stream_id, code)
        self._flush()

    # -- requests ----------------------------------------------------------------

    @property
    def remote_max_streams(self):
        if self._session == NULL:
            return 0
        return nghttp2_session_get_remote_settings(
            self._session, NGHTTP2_SETTINGS_MAX_CONCURRENT_STREAMS
        )

    @property
    def active(self):
        """Open streams on this connection."""
        return len(self._streams)

    @property
    def can_take(self):
        """Whether a new stream may open here now."""
        return (
            not self.closed
            and not self._no_new
            and not self.goaway
            and self._session != NULL
            and self.transport is not None
            and not self.transport.is_closing()
            and nghttp2_session_check_request_allowed(self._session) != 0
            and <Py_ssize_t>len(self._streams) < <Py_ssize_t>nghttp2_session_get_remote_settings(
                self._session, NGHTTP2_SETTINGS_MAX_CONCURRENT_STREAMS
            )
        )

    @property
    def usable(self):
        """Not closed, no GOAWAY, not draining: may take streams once one frees."""
        return not self.closed and not self._no_new and not self.goaway and self._session != NULL

    def no_reuse(self):
        """Open no new stream here; close once the open ones end."""
        self._no_new = True
        if not self._streams:
            self.close()

    def submit(
        self,
        bytes method not None,
        bytes scheme not None,
        bytes authority not None,
        bytes path not None,
        Headers headers not None,
        bytes body=None,
        bint streaming=False,
        bint authority_as_header=False,
        bint sized=False,
    ):
        """Open a stream for one request; returns its ``H2Stream``.

        ``sized`` (with ``streaming``): the caller's own ``content-length``
        header declares the length of the streamed body, which the caller
        keeps to.

        ``body`` bytes go out as DATA with ``content-length``; ``streaming``
        sends what ``H2Stream.send`` queues until ``end_body``; neither ends
        the stream with the HEADERS frame. Raises ``ValueError`` before
        anything is sent when a byte is not allowed, ``RuntimeError`` when
        the connection cannot take a stream.
        """
        cdef H2Stream stream
        cdef list fields = []
        cdef Py_ssize_t i
        cdef Py_ssize_t n
        cdef bytes wire
        cdef bytes line
        cdef bytes name
        cdef bytes value
        cdef nghttp2_nv nva_stack[32]
        cdef nghttp2_nv* nva = NULL
        cdef nghttp2_data_provider provider
        cdef int32_t stream_id
        if not self.can_take:
            raise RuntimeError(
                "This HTTP/2 connection cannot take a stream: it is closed, going "
                "away, or at the server's stream limit. Open a new connection."
            )
        if body is not None and streaming:
            raise ValueError("Pass a bytes body or streaming=True, not both.")
        if sized and not streaming:
            raise ValueError("sized=True is for a streamed body (streaming=True).")
        _check_fields(method, headers, sized)
        if not _all_in(_TARGET, path, False) or (path[0] != 0x2F and path != b"*"):
            raise ValueError(
                f"Invalid request target {path!r}: it must start with '/' and hold no "
                "space or control character (percent-encode them)."
            )
        if scheme != b"https" and scheme != b"http":
            raise ValueError(f"Invalid scheme {scheme!r}.")
        if not (
            _all_in(_VALUE, authority, False)
            if authority_as_header
            else _all_in(_AUTHORITY, authority, False)
        ):
            raise ValueError(f"Invalid host {authority!r} for :authority.")
        fields.append((b":method", method))
        fields.append((b":scheme", scheme))
        fields.append((b":authority", authority))
        fields.append((b":path", path))
        for i in range(headers._n):
            wire = <bytes>headers._names[i]
            line = <bytes>headers._values[i]
            name = wire[:PyBytes_GET_SIZE(wire) - 2]
            value = line[:PyBytes_GET_SIZE(line) - 2]
            if _h2_dropped(name, value):
                continue
            # Leading and trailing spaces are not allowed in an HTTP/2 value.
            fields.append((name, value.strip(b" \t")))
        if body is not None:
            fields.append((b"content-length", b"%d" % PyBytes_GET_SIZE(body)))
        n = len(fields)
        if n <= 32:
            nva = nva_stack
        else:
            nva = <nghttp2_nv*>malloc(sizeof(nghttp2_nv) * n)
            if nva == NULL:
                raise MemoryError()
        stream = H2Stream.__new__(H2Stream)
        stream.connection = self
        if body is not None and PyBytes_GET_SIZE(body) > 0:
            stream._body = body
        elif streaming:
            stream._out = _new_deque()
        try:
            for i in range(n):
                name, value = fields[i]
                nva[i].name = <uint8_t*>PyBytes_AS_STRING(name)
                nva[i].namelen = <size_t>PyBytes_GET_SIZE(name)
                nva[i].value = <uint8_t*>PyBytes_AS_STRING(value)
                nva[i].valuelen = <size_t>PyBytes_GET_SIZE(value)
                nva[i].flags = (
                    NV_NO_INDEX
                    if name == b"authorization" or name == b"proxy-authorization"
                    else 0
                )
            if stream._body is not None or stream._out is not None:
                provider.source.ptr = <void*>stream
                provider.read_callback = _h2_read_body
                stream_id = nghttp2_submit_request(
                    self._session, NULL, nva, <size_t>n, &provider, <void*>stream
                )
            else:
                stream_id = nghttp2_submit_request(
                    self._session, NULL, nva, <size_t>n, NULL, <void*>stream
                )
        finally:
            if nva != nva_stack:
                free(nva)
        if stream_id < 0:
            if stream_id == NGHTTP2_ERR_STREAM_ID_NOT_AVAILABLE:
                self._no_new = True
            raise RuntimeError(
                f"This HTTP/2 connection cannot take a stream ({_lib_error(stream_id)}). "
                "Open a new connection."
            )
        stream.stream_id = stream_id
        if not self._streams:
            self._heard = True  # the silence before this stream does not count
            self._idle_since = 0.0
        self._streams[stream_id] = stream
        self.streams_opened += 1
        self._flush()
        return stream

    # -- the tick ------------------------------------------------------------------

    cdef void tick(self, double now):
        if self.closed or self._session == NULL:
            return
        if not self.settings_received and self._settings_at > 0.0 and now >= self._settings_at:
            self.connect_failed = True
            self._fail(
                f"The server sent no HTTP/2 SETTINGS within connect_timeout "
                f"({self.settings_timeout:g}s): it may not speak HTTP/2 on this port"
            )
            return
        if self._heard:
            self._heard = False
            self._last_heard = now
        if self._streams:
            self._idle_since = 0.0
            if self._ping_out:
                if self.ping_timeout > 0.0 and now - self._ping_at >= self.ping_timeout:
                    self._fail(
                        f"No answer to a PING within ping_timeout ({self.ping_timeout:g}s): "
                        "the connection is dead"
                    )
            elif (
                self.ping_after > 0.0
                and self._last_heard > 0.0
                and now - self._last_heard >= self.ping_after
            ):
                if nghttp2_submit_ping(self._session, NGHTTP2_FLAG_NONE, NULL) == 0:
                    self._ping_out = True
                    self._ping_at = now
                    self.pings_sent += 1
                    self._flush()
        elif self.idle_close_after > 0.0 or self._no_new:
            if self._no_new:
                self.close()
            elif self._idle_since == 0.0:
                self._idle_since = now
            elif now - self._idle_since >= self.idle_close_after:
                self.close()

    cdef void drain(self):
        # The loop's server is draining: no new stream; close when idle.
        self.no_reuse()

    def close(self):
        """Say GOAWAY and close. Streams still open fail with ``failure``."""
        cdef object transport = self.transport
        if transport is None or self.closed:
            return
        if self._session != NULL and not transport.is_closing():
            nghttp2_session_terminate_session(self._session, NGHTTP2_NO_ERROR)
            self._flush()
        if not transport.is_closing():
            transport.close()

    def abort(self, why=None):
        """Drop the connection now; open streams fail with ``why``."""
        if why is not None and self.failure is None:
            self.failure = why
        if self.transport is not None:
            _abort(self.transport)

    def __repr__(self):
        return (
            f"<H2Connection streams={len(self._streams)} opened={self.streams_opened} "
            f"goaway={self.goaway} closed={self.closed}>"
        )


# -- server-sent events ----------------------------------------------------------
#
# `Response.iter_events` hands its body pieces to an `EventReader` and asks
# it for one event at a time. The rules are WHATWG's event-stream rules
# (HTML, "Server-sent events", "Event stream interpretation"):
#
# - One leading UTF-8 byte order mark is dropped. Bytes are decoded as
#   UTF-8 with replacement characters.
# - CRLF, LF or CR ends a line, also when a CR ends one piece and the LF
#   starts the next. A blank line dispatches the event.
# - A line that starts with `:` is a comment. Otherwise the field is what
#   comes before the first `:` (the whole line when there is none), and the
#   value is what follows, without one leading space. `data` appends the
#   value and a line feed to the data buffer, `event` sets the event type,
#   `id` sets the last event ID unless the value holds a NUL. `retry` and
#   other fields are ignored.
# - Dispatching does nothing when the data buffer is empty. Else the event
#   is a dict: `event` when an event type was set, `data` always (the
#   buffer without its last line feed), and `id` when the last event ID is
#   not empty. The last event ID carries over to later events.
# - Bytes after the last blank line are not an event.
#
# The result is the same however the stream is cut into pieces. Each byte
# is read once. A reader holds only what an unfinished event needs: its
# data and type, and the unfinished line. Those are counted (a data line
# with LINE_OVERHEAD more for the str it becomes), and more than `limit`
# raise `EventTooLarge` (the response ends with a protocol error). The
# line buffer is freed as soon as its line ends.

cdef extern from "Python.h":
    object PyUnicode_DecodeUTF8(const char* s, Py_ssize_t size, const char* errors)

from cpython.mem cimport PyMem_Free, PyMem_Realloc

cdef str _EV_DATA = "data"
cdef str _EV_EVENT = "event"
cdef str _EV_ID = "id"
cdef str _EV_NL = "\n"

cdef enum:
    # What one held data line costs besides its bytes, counted against the
    # limit: the str object's header (56 bytes for a non-ASCII str on 64-bit
    # CPython, rounded up by the allocator) and its list slot.
    LINE_OVERHEAD = 64

DEFAULT_MAX_EVENT_BYTES = 1024 * 1024


class EventTooLarge(ValueError):
    """An unfinished server-sent event holds more bytes than the reader's limit."""


cdef inline str _utf8(const char* s, Py_ssize_t n):
    if n <= 0:
        return ""
    return <str>PyUnicode_DecodeUTF8(s, n, "replace")


@cython.final
@cython.no_gc
cdef class EventReader:
    """Server-sent events from body pieces: `feed` bytes, `next` an event or None.

    `limit` caps what one unfinished event holds (its type, its data lines
    with LINE_OVERHEAD each, and the line not yet ended); `next` raises
    `EventTooLarge` past it. Every method and property takes the object's
    critical section, so two threads at once are serialized.
    """

    cdef object _piece         # the bytes being read, or None
    cdef Py_ssize_t _pos       # the next byte of _piece to read
    cdef object _more          # pieces fed while _piece was unread (a deque), or None
    cdef char* _line           # the line not yet ended, copied from earlier pieces
    cdef Py_ssize_t _line_len
    cdef Py_ssize_t _line_cap
    cdef bint _after_cr        # the last byte read was a CR: one LF that follows belongs to it
    cdef int _bom              # bytes of a leading BOM matched so far; -1 once decided
    cdef str _first            # the first data line of the event
    cdef list _rest            # the data lines after it
    cdef str _event            # the event type buffer
    cdef str _last_id          # the last event ID
    cdef Py_ssize_t _held      # bytes held for the event: data, type (not the open line)
    cdef Py_ssize_t _event_len
    cdef Py_ssize_t _limit
    cdef bint _failed

    def __cinit__(self, Py_ssize_t limit=DEFAULT_MAX_EVENT_BYTES):
        if limit <= 0:
            raise ValueError("limit must be positive")
        self._limit = limit
        self._piece = None
        self._more = None
        self._line = NULL
        self._bom = 0
        self._event = ""
        self._last_id = ""

    def __dealloc__(self):
        PyMem_Free(self._line)

    def feed(self, data):
        """Add body bytes: bytes, bytearray or memoryview (copied unless bytes)."""
        if type(data) is not bytes:
            if not isinstance(data, (bytes, bytearray, memoryview)):
                raise TypeError(
                    f"EventReader.feed takes bytes, not {type(data).__name__}"
                )
            data = bytes(data)
        if PyBytes_GET_SIZE(data) == 0:
            return
        with cython.critical_section(self):
            if self._failed:
                return
            if self._piece is None:
                self._piece = data
                self._pos = 0
            else:
                if self._more is None:
                    self._more = _new_deque()
                self._more.append(data)

    def next(self):
        """The next event as a dict, or None until more bytes arrive."""
        with cython.critical_section(self):
            return self._next()

    @property
    def buffered(self):
        """Bytes held: pieces not read yet, the open line, the event's data and type."""
        cdef Py_ssize_t n
        with cython.critical_section(self):
            n = self._line_len + self._held
            if self._piece is not None:
                n += PyBytes_GET_SIZE(self._piece) - self._pos
            if self._more is not None:
                for piece in self._more:
                    n += PyBytes_GET_SIZE(piece)
            return n

    @property
    def last_event_id(self):
        with cython.critical_section(self):
            return self._last_id

    @property
    def limit(self):
        """The most bytes one unfinished event may hold."""
        with cython.critical_section(self):
            return self._limit

    @limit.setter
    def limit(self, Py_ssize_t value):
        if value <= 0:
            raise ValueError("limit must be positive")
        with cython.critical_section(self):
            self._limit = value

    cdef void _fail_too_large(self) noexcept:
        self._failed = True
        self._piece = None
        self._pos = 0
        if self._more is not None:
            self._more.clear()
            self._more = None
        if self._line != NULL:
            PyMem_Free(self._line)
            self._line = NULL
        self._line_len = 0
        self._line_cap = 0
        self._first = None
        self._rest = None
        self._event = ""
        self._held = 0
        self._event_len = 0
        self._bom = -1
        self._after_cr = False

    cdef object _next(self):
        cdef object piece
        cdef const char* p
        cdef Py_ssize_t n, pos, i, after
        cdef bint trailing_cr
        cdef unsigned char c
        cdef object event
        if self._failed:
            raise EventTooLarge(
                f"A server-sent event is larger than {self._limit} bytes"
            )
        while self._piece is not None:
            piece = self._piece  # holds the bytes while `p` points into them
            p = PyBytes_AS_STRING(piece)
            n = PyBytes_GET_SIZE(piece)
            pos = self._pos
            try:
                if self._bom >= 0:
                    pos = self._skip_bom(p, n, pos)
                if self._after_cr and pos < n:
                    self._after_cr = False
                    if p[pos] == 10:
                        pos += 1
                while pos < n:
                    i = pos
                    while i < n:
                        c = <unsigned char>p[i]
                        if c == 10 or c == 13:
                            break
                        i += 1
                    if i == n:
                        # The line goes on in the next piece: keep its bytes.
                        self._keep(p + pos, n - pos)
                        pos = n
                        break
                    trailing_cr = False
                    if p[i] == 13:
                        if i + 1 < n:
                            after = i + 2 if p[i + 1] == 10 else i + 1
                        else:
                            after = i + 1
                            trailing_cr = True
                    else:
                        after = i + 1
                    if self._line_len:
                        self._keep(p + pos, i - pos)
                        try:
                            event = self._line_done(self._line, self._line_len)
                        finally:
                            self._line_len = 0
                            # The line is done: keep a buffer only while one is open.
                            PyMem_Free(self._line)
                            self._line = NULL
                            self._line_cap = 0
                    else:
                        self._check(i - pos)
                        event = self._line_done(p + pos, i - pos)
                    if trailing_cr:
                        self._after_cr = True
                    pos = after
                    if event is not None:
                        self._advance(pos, n)
                        return event
                self._advance(pos, n)
            except EventTooLarge:
                self._fail_too_large()
                raise
            except BaseException:
                self._advance(pos, n)
                raise
        return None

    cdef inline void _advance(self, Py_ssize_t pos, Py_ssize_t n):
        # Done with the current piece at `pos`: move on, or let it go.
        if pos < n:
            self._pos = pos
            return
        self._pos = 0
        if self._more:
            self._piece = self._more.popleft()
        else:
            self._piece = None

    cdef Py_ssize_t _skip_bom(self, const char* p, Py_ssize_t n, Py_ssize_t pos) except -1:
        cdef const char* bom = b"\xef\xbb\xbf"
        while self._bom >= 0 and pos < n:
            if p[pos] == bom[self._bom]:
                pos += 1
                self._bom += 1
                if self._bom == 3:
                    self._bom = -1
            else:
                # Not a BOM: the bytes matched so far start the first line.
                self._keep(bom, self._bom)
                self._bom = -1
        return pos

    cdef int _check(self, Py_ssize_t more) except -1:
        if (
            self._held > self._limit
            or self._line_len > self._limit - self._held
            or more > self._limit - self._held - self._line_len
        ):
            raise EventTooLarge(
                f"A server-sent event is larger than {self._limit} bytes"
            )
        return 0

    cdef int _keep(self, const char* s, Py_ssize_t n) except -1:
        cdef Py_ssize_t cap
        cdef char* grown
        if n <= 0:
            return 0
        self._check(n)
        if n > PY_SSIZE_T_MAX - self._line_len:
            raise MemoryError()
        if self._line_len + n > self._line_cap:
            if not self._line_cap:
                cap = 64
            elif self._line_cap > PY_SSIZE_T_MAX // 2:
                cap = self._line_len + n
            else:
                cap = self._line_cap * 2
            while cap < self._line_len + n:
                if cap > PY_SSIZE_T_MAX // 2:
                    cap = self._line_len + n
                    break
                cap *= 2
            grown = <char*>PyMem_Realloc(self._line, <size_t>cap)
            if grown == NULL:
                raise MemoryError()
            self._line = grown
            self._line_cap = cap
        memcpy(self._line + self._line_len, s, <size_t>n)
        self._line_len += n
        return 0

    cdef object _line_done(self, const char* s, Py_ssize_t n):
        cdef const char* colon
        cdef Py_ssize_t name_len, start, size
        cdef str value
        if n == 0:
            return self._dispatch()
        if s[0] == 58:  # a comment
            return None
        colon = <const char*>memchr(s, 58, <size_t>n)
        if colon == NULL:
            name_len = n
            start = n
        else:
            name_len = colon - s
            start = name_len + 1
            if start < n and s[start] == 32:
                start += 1
        size = n - start
        if name_len == 4 and memcmp(s, b"data", 4) == 0:
            value = _utf8(s + start, size)
            if self._first is None:
                self._first = value
            elif self._rest is None:
                self._rest = [value]
            else:
                self._rest.append(value)
            # A held line costs a str and a list slot besides its bytes.
            self._held += size + 1 + LINE_OVERHEAD
        elif name_len == 5 and memcmp(s, b"event", 5) == 0:
            self._event = _utf8(s + start, size)
            self._held += size - self._event_len
            self._event_len = size
        elif name_len == 2 and memcmp(s, b"id", 2) == 0:
            if memchr(s + start, 0, <size_t>size) == NULL:
                self._last_id = _utf8(s + start, size)
        return None

    cdef object _dispatch(self):
        cdef dict event
        cdef str first = self._first
        cdef list rest = self._rest
        cdef str kind = self._event
        self._first = None
        self._rest = None
        self._event = ""
        self._held = 0
        self._event_len = 0
        if first is None:
            return None  # an empty data buffer dispatches nothing
        event = {}
        if kind:
            event[_EV_EVENT] = kind
        if rest is None:
            event[_EV_DATA] = first
        else:
            rest.insert(0, first)
            event[_EV_DATA] = _EV_NL.join(rest)
        if self._last_id:
            event[_EV_ID] = self._last_id
        return event


# -- last: this module's functions that the request path calls from Python --

cdef extern from "Python.h":
    PyObject* PyDict_GetItemString(object d, const char* key)

# The process-wide helpers (`freeze`, `freeze_code`, `Shared`) live in
# stario_cython.exchange; this module needs only the C rule.
cdef extern from "stario_immortal.h":
    int stario_immortalize_owned(PyObject* op)


cdef void _freeze_functions(dict namespace) noexcept:
    """Make the module-level functions that Python code calls per request immortal.

    A Cython function object is an ordinary object to the interpreter:
    every call from another thread writes its refcount. Only the module
    dict refers to these, and the importing thread built them.
    """
    cdef PyObject* fn
    cdef const char* name
    for name in (b"plain_url", b"split_plain", b"check_request"):
        fn = PyDict_GetItemString(namespace, name)
        if fn != NULL:
            stario_immortalize_owned(fn)


_freeze_functions(globals())
