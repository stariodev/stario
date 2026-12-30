"""Response header list (``w.headers``). Included into ``exchange.pyx``."""

cdef enum:
    INTERN_MAX = 48
    INTERN_TABLE_SIZE = 64

cdef extern from *:
    """
    #include <Python.h>
    #include <stdint.h>

    static uint8_t stario_hdr_lower[256];
    static uint8_t stario_hdr_value_ok[256];
    static int stario_hdr_lower_ready;

    static void stario_hdr_lower_init(void) {
        static const char valid[] =
            "!#$%&'*+-.^_`|~0123456789"
            "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
            "abcdefghijklmnopqrstuvwxyz";
        const unsigned char* p;
        int i;
        if (stario_hdr_lower_ready) {
            return;
        }
        for (i = 0; i < 256; i++) {
            stario_hdr_lower[i] = 0;
            stario_hdr_value_ok[i] = (uint8_t)(i == 0x09 || (i >= 0x20 && i != 0x7F));
        }
        for (p = (const unsigned char*)valid; *p; p++) {
            unsigned char c = *p;
            stario_hdr_lower[c] = (c >= 'A' && c <= 'Z') ? (unsigned char)(c + 32) : c;
        }
        stario_hdr_lower_ready = 1;
    }

    static int stario_fold_header_name(
        PyObject* name,
        char* buf,
        Py_ssize_t cap,
        Py_ssize_t* out_n
    ) {
        Py_ssize_t i;
        Py_ssize_t n;
        int kind;
        void* data;
        if (!PyUnicode_Check(name)) {
            PyErr_SetString(PyExc_TypeError, "header name must be str");
            return -1;
        }
        n = PyUnicode_GET_LENGTH(name);
        if (n == 0) {
            PyErr_SetString(PyExc_ValueError, "Invalid header name: empty");
            return -1;
        }
        if (n >= cap) {
            PyErr_SetString(PyExc_ValueError, "Invalid header name: too long");
            return -1;
        }
        kind = PyUnicode_KIND(name);
        data = PyUnicode_DATA(name);
        for (i = 0; i < n; i++) {
            Py_UCS4 ch = PyUnicode_READ(kind, data, i);
            uint8_t mapped;
            if (ch > 255) {
                PyErr_Format(PyExc_ValueError, "Invalid header name: %R", name);
                return -1;
            }
            mapped = stario_hdr_lower[(uint8_t)ch];
            if (mapped == 0) {
                PyErr_Format(PyExc_ValueError, "Invalid header name: %R", name);
                return -1;
            }
            buf[i] = (char)mapped;
        }
        *out_n = n;
        return 0;
    }

    static int stario_dict_get_ref(PyObject* d, PyObject* key, PyObject** out) {
        return PyDict_GetItemRef(d, key, out);
    }

    static int stario_header_value_ok(const unsigned char* p, Py_ssize_t n) {
        Py_ssize_t i;
        for (i = 0; i < n; i++) {
            if (!stario_hdr_value_ok[p[i]]) {
                return 0;
            }
        }
        return 1;
    }
    """
    int stario_fold_header_name(
        object name,
        char* buf,
        Py_ssize_t cap,
        Py_ssize_t* out_n,
    ) except -1
    int stario_dict_get_ref(object d, object key, PyObject** out) except -1
    int stario_header_value_ok(const unsigned char* p, Py_ssize_t n) noexcept
    void stario_hdr_lower_init() noexcept
    const uint8_t stario_hdr_lower[256]


# Open-addressed name→index table: 0 is empty, else the intern index + 1.
cdef const char* _INTERN_C[INTERN_MAX]
cdef Py_ssize_t _INTERN_N[INTERN_MAX]
cdef uint8_t _INTERN_SLOT[INTERN_TABLE_SIZE]
cdef list _INTERN_WIRE = []
cdef int _INTERN_COUNT = 0


cdef inline uint32_t _hash_bytes(const char* src, size_t n) noexcept:
    cdef uint32_t value = <uint32_t>2166136261
    cdef size_t i
    for i in range(n):
        value = (
            value ^ <uint8_t>src[i]
        ) * <uint32_t>16777619
    return value


cdef object _make_wire_name(const char* src, size_t n):
    cdef object wire = PyBytes_FromStringAndSize(NULL, <Py_ssize_t>(n + 2))
    cdef char* dst = PyBytes_AS_STRING(wire)
    if n:
        memcpy(dst, src, n)
    dst[n] = ':'
    dst[n + 1] = ' '
    return wire


cdef void _intern_add(const char* src):
    global _INTERN_COUNT
    cdef Py_ssize_t n = 0
    cdef int index = _INTERN_COUNT
    cdef uint32_t slot
    cdef object wire_name
    if index >= INTERN_MAX:
        return
    while src[n] != 0:
        n += 1
    _INTERN_C[index] = src
    _INTERN_N[index] = n
    wire_name = _make_wire_name(src, <size_t>n)
    stario_immortalize(<PyObject*>wire_name)
    _INTERN_WIRE.append(wire_name)
    slot = _hash_bytes(src, <size_t>n) & (INTERN_TABLE_SIZE - 1)
    while _INTERN_SLOT[slot] != 0:
        slot = (slot + 1) & (INTERN_TABLE_SIZE - 1)
    _INTERN_SLOT[slot] = <uint8_t>(index + 1)
    _INTERN_COUNT = index + 1


cdef void _init_intern() noexcept:
    if _INTERN_COUNT:
        return
    _intern_add("host")
    _intern_add("connection")
    _intern_add("cache-control")
    _intern_add("sec-ch-ua")
    _intern_add("sec-ch-ua-mobile")
    _intern_add("sec-ch-ua-platform")
    _intern_add("upgrade-insecure-requests")
    _intern_add("user-agent")
    _intern_add("accept")
    _intern_add("sec-fetch-site")
    _intern_add("sec-fetch-mode")
    _intern_add("sec-fetch-user")
    _intern_add("sec-fetch-dest")
    _intern_add("accept-encoding")
    _intern_add("accept-language")
    _intern_add("cookie")
    _intern_add("referer")
    _intern_add("origin")
    _intern_add("dnt")
    _intern_add("priority")
    _intern_add("pragma")
    _intern_add("sec-gpc")
    _intern_add("x-requested-with")
    _intern_add("content-type")
    _intern_add("content-length")
    _intern_add("content-encoding")
    _intern_add("transfer-encoding")
    _intern_add("expect")
    _intern_add("vary")
    _intern_add("location")
    _intern_add("allow")
    _intern_add("last-event-id")
    _intern_add("date")
    _intern_add("set-cookie")
    _intern_add("authorization")
    _intern_add("proxy-authorization")
    _intern_add("idempotency-key")
    stario_immortalize(<PyObject*>_INTERN_WIRE)


_init_intern()
# Fill the name and value tables at import, under the import lock: a lazy
# first use could race between threads on a free-threaded build.
stario_hdr_lower_init()


cdef int _fold_header_name(object name, char* buf, Py_ssize_t* out_n) except -1:
    return stario_fold_header_name(name, buf, <Py_ssize_t>HEADER_NAME_STACK, out_n)


cdef const uint8_t* header_name_table() noexcept:
    return stario_hdr_lower


cdef inline int _intern_lookup(const char* src, size_t n) noexcept:
    cdef uint32_t slot
    cdef uint8_t entry
    cdef int index
    slot = _hash_bytes(src, n) & (INTERN_TABLE_SIZE - 1)
    while True:
        entry = _INTERN_SLOT[slot]
        if entry == 0:
            return -1
        index = <int>entry - 1
        if (
            _INTERN_N[index] == <Py_ssize_t>n
            and memcmp(_INTERN_C[index], src, n) == 0
        ):
            return index
        slot = (slot + 1) & (INTERN_TABLE_SIZE - 1)


cdef object _intern_wire_lower(const char* lower, size_t n):
    cdef int index
    if n >= HEADER_NAME_STACK:
        raise ValueError("Invalid header name: too long")
    index = _intern_lookup(lower, n)
    if index < 0:
        return _make_wire_name(lower, n)
    return _INTERN_WIRE[index]


# Identity-compared wire names for the headers respond()/vary write/check itself.
cdef object WIRE_DATE = _intern_wire_lower("date", 4)
cdef object WIRE_CONTENT_TYPE = _intern_wire_lower("content-type", 12)
cdef object WIRE_CONTENT_LENGTH = _intern_wire_lower("content-length", 14)
cdef object WIRE_CONTENT_ENCODING = _intern_wire_lower("content-encoding", 16)
cdef object WIRE_TRANSFER_ENCODING = _intern_wire_lower("transfer-encoding", 17)
cdef object WIRE_VARY = _intern_wire_lower("vary", 4)
cdef object WIRE_CONNECTION = _intern_wire_lower("connection", 10)


cdef object _value_line(object value):
    cdef bytes raw = <bytes>value
    cdef Py_ssize_t n = PyBytes_GET_SIZE(raw)
    cdef object out = PyBytes_FromStringAndSize(NULL, n + 2)
    cdef char* dst = PyBytes_AS_STRING(out)
    if n:
        memcpy(dst, PyBytes_AS_STRING(raw), <size_t>n)
    dst[n] = '\r'
    dst[n + 1] = '\n'
    return out


cdef object _bare_bytes(object stored, Py_ssize_t suffix):
    cdef bytes raw = <bytes>stored
    cdef Py_ssize_t n = PyBytes_GET_SIZE(raw)
    if n < suffix:
        return raw
    return PyBytes_FromStringAndSize(PyBytes_AS_STRING(raw), n - suffix)


cdef inline object _bare_str(object stored, Py_ssize_t suffix):
    cdef bytes raw = <bytes>stored
    cdef Py_ssize_t n = PyBytes_GET_SIZE(raw)
    if n <= suffix:
        return ""
    return PyUnicode_DecodeLatin1(PyBytes_AS_STRING(raw), n - suffix, NULL)


cdef int _ba_append(
    bytearray ba,
    Py_ssize_t* length,
    const char* src,
    Py_ssize_t n,
) except -1:
    cdef Py_ssize_t need
    cdef Py_ssize_t cap = PyByteArray_GET_SIZE(ba)
    cdef Py_ssize_t next_cap
    if n <= 0:
        return 0
    if n > PY_SSIZE_T_MAX - length[0]:
        raise MemoryError()
    need = length[0] + n
    if need > cap:
        if cap == 0:
            next_cap = 256
        elif cap > PY_SSIZE_T_MAX // 2:
            next_cap = need
        else:
            next_cap = cap * 2
        if next_cap < need:
            next_cap = need
        if PyByteArray_Resize(ba, next_cap) < 0:
            raise MemoryError()
    memcpy(PyByteArray_AS_STRING(ba) + length[0], src, <size_t>n)
    length[0] = need
    return 0


cdef inline bint _wire_is(
    object wire,
    const char* name,
    Py_ssize_t n,
) noexcept:
    cdef bytes raw
    cdef Py_ssize_t wn
    cdef const char* ws
    raw = <bytes>wire
    wn = PyBytes_GET_SIZE(raw)
    if wn != n + 2:
        return False
    ws = PyBytes_AS_STRING(raw)
    return (
        memcmp(ws, name, <size_t>n) == 0
        and ws[n] == ':'
        and ws[n + 1] == ' '
    )


cdef object _encode_value(str value):
    cdef bytes raw
    try:
        raw = value.encode("latin-1")
    except UnicodeEncodeError:
        raise ValueError(f"Invalid header value: {value}")
    if not stario_header_value_ok(
        <const unsigned char*>PyBytes_AS_STRING(raw),
        PyBytes_GET_SIZE(raw),
    ):
        raise ValueError(f"Invalid header value: {value}")
    return raw


cdef object _encode_value_bytes(object value):
    cdef bytes raw
    if isinstance(value, str):
        return _encode_value(value)
    if not isinstance(value, bytes):
        raise ValueError("Invalid header value")
    raw = <bytes>value
    if not stario_header_value_ok(
        <const unsigned char*>PyBytes_AS_STRING(raw),
        PyBytes_GET_SIZE(raw),
    ):
        raise ValueError("Invalid header value")
    return raw


# Common content-types. Identity hits skip the CR/LF scan and write no
# shared state; equal-but-not-identical bytes reuse the immortalized cache
# entry (never cleared, capped at 64 entries and 256 bytes).
cdef object CT_TEXT_PLAIN = b"text/plain"
cdef object CT_TEXT_PLAIN_UTF8 = b"text/plain; charset=utf-8"
cdef object CT_JSON = b"application/json"
cdef object CT_JSON_UTF8 = b"application/json; charset=utf-8"
cdef object CT_HTML_UTF8 = b"text/html; charset=utf-8"
cdef object CT_OCTET = b"application/octet-stream"
stario_immortalize_owned(<PyObject*>CT_TEXT_PLAIN)
stario_immortalize_owned(<PyObject*>CT_TEXT_PLAIN_UTF8)
stario_immortalize_owned(<PyObject*>CT_JSON)
stario_immortalize_owned(<PyObject*>CT_JSON_UTF8)
stario_immortalize_owned(<PyObject*>CT_HTML_UTF8)
stario_immortalize_owned(<PyObject*>CT_OCTET)

cdef dict _CT_CACHE = {
    CT_TEXT_PLAIN: CT_TEXT_PLAIN,
    CT_TEXT_PLAIN_UTF8: CT_TEXT_PLAIN_UTF8,
    CT_JSON: CT_JSON,
    CT_JSON_UTF8: CT_JSON_UTF8,
    CT_HTML_UTF8: CT_HTML_UTF8,
    CT_OCTET: CT_OCTET,
}
stario_immortalize(<PyObject*>_CT_CACHE)


cdef object _content_type_checked(object value):
    """Validate a Content-Type outside the common-type cache (``respond()``)."""
    try:
        return _encode_value_bytes(value)
    except ValueError as exc:
        raise StarioError(
            "Invalid Content-Type",
            context={"content_type": repr(value)[:120]},
            help_text="Content-Type must be a header value without CR or LF.",
        ) from exc


cdef inline object _content_type_bytes(object value):
    """``respond()``'s Content-Type as wire bytes; StarioError if invalid."""
    cdef PyObject* hit = NULL
    cdef object cached
    cdef object frozen
    if (
        value is CT_TEXT_PLAIN_UTF8
        or value is CT_HTML_UTF8
        or value is CT_JSON_UTF8
        or value is CT_JSON
        or value is CT_TEXT_PLAIN
        or value is CT_OCTET
    ):
        return value
    if type(value) is bytes:
        if stario_dict_get_ref(_CT_CACHE, value, &hit) > 0:
            cached = <object>hit
            Py_DECREF(cached)
            return cached
    value = _content_type_checked(value)
    if type(value) is bytes and PyBytes_GET_SIZE(value) <= 256 and len(_CT_CACHE) < 64:
        frozen = PyBytes_FromStringAndSize(
            PyBytes_AS_STRING(value), PyBytes_GET_SIZE(value)
        )
        stario_immortalize(<PyObject*>frozen)
        return _CT_CACHE.setdefault(frozen, frozen)
    return value


def encode_header_value(str value not None):
    """Validate and return wire bytes for a header value."""
    return _encode_value(value)


cdef inline bytes _trusted_bytes(object value):
    if type(value) is bytes:
        return <bytes>value
    if type(value) is str:
        return (<str>value).encode("latin-1")
    raise TypeError(
        f"Header keys and values must be str or bytes, not {type(value).__name__}"
    )


cdef object RESPOND_DATE_ERROR = (
    "Date is emitted by respond(); do not set it on w.headers."
)
cdef object RESPOND_TE_ERROR = (
    "respond() always sends Content-Length; do not set Transfer-Encoding."
)


cdef inline int _validate_hdr_key(
    object key, char* buf, Py_ssize_t* out_n
) except -1:
    cdef Py_ssize_t n
    cdef Py_ssize_t i
    cdef const unsigned char* p
    cdef uint8_t mapped
    if type(key) is str:
        _fold_header_name(key, buf, out_n)
        return 0
    if type(key) is bytes:
        n = PyBytes_GET_SIZE(key)
        if n == 0:
            raise ValueError("Invalid header name: empty")
        if n >= HEADER_NAME_STACK:
            raise ValueError("Invalid header name: too long")
        p = <const unsigned char*>PyBytes_AS_STRING(key)
        for i in range(n):
            mapped = stario_hdr_lower[p[i]]
            if mapped == 0:
                raise ValueError(f"Invalid header name: {key!r}")
            buf[i] = <char>mapped
        out_n[0] = n
        return 0
    raise TypeError(
        f"Headers() keys and values must be str or bytes, not {type(key).__name__}"
    )


cdef inline bytes _validate_hdr_val(object value):
    cdef bytes raw
    if type(value) is str:
        return _encode_value(value)
    if type(value) is bytes:
        raw = <bytes>value
        if not stario_header_value_ok(
            <const unsigned char*>PyBytes_AS_STRING(raw),
            PyBytes_GET_SIZE(raw),
        ):
            raise ValueError("Invalid header value")
        return raw
    raise TypeError(
        f"Header keys and values must be str or bytes, not {type(value).__name__}"
    )


@cython.final
@cython.no_gc
cdef class Headers:
    def __init__(self, raw_header_data=None):
        cdef object key
        cdef object value
        cdef object item
        cdef char buf[HEADER_NAME_STACK]
        cdef Py_ssize_t n
        self._names = []
        self._values = []
        self._n = 0
        if raw_header_data:
            if isinstance(raw_header_data, (Headers, RequestHeaders)):
                for key, value in raw_header_data.unsafe_items():
                    _validate_hdr_key(key, buf, &n)
                    self._add_lower(buf, n, _validate_hdr_val(value))
            else:
                for key, value in raw_header_data.items():
                    _validate_hdr_key(key, buf, &n)
                    if type(value) is list:
                        for item in value:
                            self._add_lower(buf, n, _validate_hdr_val(item))
                    else:
                        self._set_lower(buf, n, _validate_hdr_val(value))

    cdef Py_ssize_t _find_lower(self, const char* lower, Py_ssize_t n) noexcept:
        cdef Py_ssize_t i
        for i in range(self._n):
            if _wire_is(self._names[i], lower, n):
                return i
        return -1

    cdef Py_ssize_t _compact_except_lower(
        self, const char* lower, Py_ssize_t n
    ) noexcept:
        cdef Py_ssize_t i
        cdef Py_ssize_t w = 0
        for i in range(self._n):
            if _wire_is(self._names[i], lower, n):
                continue
            if w != i:
                self._names[w] = self._names[i]
                self._values[w] = self._values[i]
            w += 1
        for i in range(w, self._n):
            self._names[i] = None
            self._values[i] = None
        return w

    cdef void _store_at(self, Py_ssize_t index, object wire, object line):
        cdef Py_ssize_t size = <Py_ssize_t>len(self._names)
        if index < size:
            self._names[index] = wire
            self._values[index] = line
            return
        self._names.append(wire)
        self._values.append(line)

    cdef object c_get(self, object name):
        cdef bytes key = <bytes>name
        cdef char buf[HEADER_NAME_STACK]
        cdef Py_ssize_t n = PyBytes_GET_SIZE(key)
        cdef Py_ssize_t i
        if self._n == 0 or n >= HEADER_NAME_STACK:
            return None
        _lower_copy(buf, PyBytes_AS_STRING(key), <size_t>n)
        i = self._find_lower(buf, n)
        if i < 0:
            return None
        return _bare_bytes(self._values[i], 2)

    cdef void _set_lower(self, const char* lower, Py_ssize_t n, object value):
        cdef object wire = _intern_wire_lower(lower, <size_t>n)
        cdef object line = _value_line(value)
        cdef Py_ssize_t w = self._compact_except_lower(lower, n)
        self._store_at(w, wire, line)
        self._n = w + 1

    cdef void _add_lower(self, const char* lower, Py_ssize_t n, object value):
        self._store_at(
            self._n,
            _intern_wire_lower(lower, <size_t>n),
            _value_line(value),
        )
        self._n += 1

    cdef void c_set(self, object name, object value):
        cdef bytes key = <bytes>name
        cdef char buf[HEADER_NAME_STACK]
        cdef Py_ssize_t n = PyBytes_GET_SIZE(key)
        if n >= HEADER_NAME_STACK:
            raise ValueError("Invalid header name: too long")
        _lower_copy(buf, PyBytes_AS_STRING(key), <size_t>n)
        self._set_lower(buf, n, value)

    cdef void c_add(self, object name, object value):
        cdef bytes key = <bytes>name
        cdef char buf[HEADER_NAME_STACK]
        cdef Py_ssize_t n = PyBytes_GET_SIZE(key)
        if n >= HEADER_NAME_STACK:
            raise ValueError("Invalid header name: too long")
        _lower_copy(buf, PyBytes_AS_STRING(key), <size_t>n)
        self._add_lower(buf, n, value)

    cdef void c_remove(self, object name):
        cdef bytes key = <bytes>name
        cdef char buf[HEADER_NAME_STACK]
        cdef Py_ssize_t n = PyBytes_GET_SIZE(key)
        if n >= HEADER_NAME_STACK:
            return
        _lower_copy(buf, PyBytes_AS_STRING(key), <size_t>n)
        self._n = self._compact_except_lower(buf, n)

    cdef void c_clear(self) noexcept:
        cdef Py_ssize_t i
        for i in range(self._n):
            self._names[i] = None
            self._values[i] = None
        self._n = 0

    cdef bint c_empty(self) noexcept:
        return self._n == 0

    cdef bint c_connection_close(self) noexcept:
        cdef Py_ssize_t i
        cdef bytes raw
        cdef Py_ssize_t n
        for i in range(self._n):
            if self._names[i] is WIRE_CONNECTION:
                raw = <bytes>self._values[i]
                n = PyBytes_GET_SIZE(raw)
                if n >= 2 and _contains_token(
                    PyBytes_AS_STRING(raw), <size_t>(n - 2), "close", 5
                ):
                    return True
        return False

    cdef bint c_vary_contains(self, object token):
        cdef object token_lower = token.lower()
        cdef Py_ssize_t i
        cdef object value
        cdef object part
        for i in range(self._n):
            if self._names[i] is not WIRE_VARY:
                continue
            value = _bare_bytes(self._values[i], 2)
            for raw_part in value.split(b","):
                part = raw_part.strip()
                if part == b"*" or part.lower() == token_lower:
                    return True
        return False

    cdef void c_merge_vary(self, object token):
        cdef Py_ssize_t i
        cdef object value
        cdef object raw_part
        cdef object part
        cdef object token_lower = token.lower()
        cdef list kept = []
        cdef bint has_vary = False
        for i in range(self._n):
            if self._names[i] is not WIRE_VARY:
                continue
            has_vary = True
            value = _bare_bytes(self._values[i], 2)
            for raw_part in value.split(b","):
                part = raw_part.strip()
                if not part:
                    continue
                if part == b"*" or part.lower() == token_lower:
                    return
                kept.append(part)
        if not has_vary or not kept:
            self._set_lower("vary", 4, token)
            return
        kept.append(token)
        self._set_lower("vary", 4, b", ".join(kept))

    cdef int _write_pair_at(
        self,
        object buf,
        Py_ssize_t* length,
        Py_ssize_t index,
    ) except -1:
        cdef bytes name = <bytes>self._names[index]
        cdef bytes value = <bytes>self._values[index]
        _ba_append(
            buf,
            length,
            PyBytes_AS_STRING(name),
            PyBytes_GET_SIZE(name),
        )
        _ba_append(
            buf,
            length,
            PyBytes_AS_STRING(value),
            PyBytes_GET_SIZE(value),
        )
        return 0

    cdef int c_write_wire_ba(
        self,
        object buf,
        Py_ssize_t* length,
    ) except -1:
        cdef Py_ssize_t i
        for i in range(self._n):
            self._write_pair_at(buf, length, i)
        return 0

    cdef object c_scan_respond(self, object content_type):
        """Validate ``w.headers`` against a one-shot respond; collect CE/CL.

        Identity hits on the interned wire names: anything the writer emits
        itself (Date, TE, a mismatched Content-Type) is a usage error.
        """
        cdef Py_ssize_t i
        cdef object name
        cdef object value
        cdef object existing_ce = None
        cdef object existing_cl = None
        for i in range(self._n):
            name = self._names[i]
            if name is WIRE_DATE:
                raise StarioRuntime(
                    RESPOND_DATE_ERROR,
                    help_text="The writer supplies Date on every response.",
                )
            if name is WIRE_TRANSFER_ENCODING:
                raise StarioRuntime(
                    RESPOND_TE_ERROR,
                    help_text="Use write_headers() when you need chunked encoding.",
                )
            if name is WIRE_CONTENT_TYPE:
                value = _bare_bytes(self._values[i], 2)
                if value != content_type:
                    raise StarioRuntime(
                        "Content-Type on w.headers does not match respond()",
                        context={"headers": value, "respond": content_type},
                        help_text=(
                            "Omit Content-Type on w.headers and pass it as "
                            "respond()'s content_type argument. If you set it, "
                            "it must match."
                        ),
                    )
                continue
            if name is WIRE_CONTENT_LENGTH:
                existing_cl = _bare_bytes(self._values[i], 2)
                continue
            if name is WIRE_CONTENT_ENCODING:
                existing_ce = _bare_bytes(self._values[i], 2)
        return existing_ce, existing_cl

    cdef void c_require_respond_length(
        self,
        object existing_cl,
        object expected,
    ) except *:
        if existing_cl is None:
            return
        if existing_cl != expected:
            raise StarioRuntime(
                "Content-Length on w.headers does not match respond()",
                context={"headers": existing_cl, "respond": expected},
                help_text=(
                    "Omit Content-Length on w.headers; respond() derives it from "
                    "the on-wire body (after compression). If you set it, it must match."
                ),
            )

    cdef int c_write_respond_pairs(
        self,
        object buf,
        Py_ssize_t* length,
        bint skip_ce,
    ) except -1:
        cdef Py_ssize_t i
        cdef object name
        for i in range(self._n):
            name = self._names[i]
            if (
                name is WIRE_CONTENT_TYPE
                or name is WIRE_CONTENT_LENGTH
                or (skip_ce and name is WIRE_CONTENT_ENCODING)
            ):
                continue
            self._write_pair_at(buf, length, i)
        return 0

    def add(self, str name not None, str value not None):
        cdef char buf[HEADER_NAME_STACK]
        cdef Py_ssize_t n
        _fold_header_name(name, buf, &n)
        self._add_lower(buf, n, _encode_value(value))

    def unsafe_add(self, bytes name not None, bytes value not None):
        self.c_add(name, value)

    def set(self, str name not None, str value not None):
        cdef char buf[HEADER_NAME_STACK]
        cdef Py_ssize_t n
        _fold_header_name(name, buf, &n)
        self._set_lower(buf, n, _encode_value(value))

    def unsafe_set(self, bytes name not None, bytes value not None):
        self.c_set(name, value)

    def unsafe_merge_vary(self, bytes token not None):
        """Append `token` to `Vary` unless it, or `*`, is already listed."""
        self.c_merge_vary(token)

    def setdefault(self, str name not None, str value not None):
        cdef char buf[HEADER_NAME_STACK]
        cdef Py_ssize_t n
        cdef Py_ssize_t i
        cdef object encoded
        _fold_header_name(name, buf, &n)
        i = self._find_lower(buf, n)
        if i >= 0:
            return _bare_str(self._values[i], 2)
        encoded = _encode_value(value)
        self._add_lower(buf, n, encoded)
        return value if type(value) is str else encoded.decode("latin-1")

    def get(self, str name not None, default=None):
        cdef char buf[HEADER_NAME_STACK]
        cdef Py_ssize_t n
        cdef Py_ssize_t i
        _fold_header_name(name, buf, &n)
        i = self._find_lower(buf, n)
        if i < 0:
            return default
        return _bare_str(self._values[i], 2)

    def unsafe_get(self, bytes name not None, default=None):
        cdef object value = self.c_get(name)
        if value is None:
            return default
        return value

    def getlist(self, str name not None):
        cdef char buf[HEADER_NAME_STACK]
        cdef Py_ssize_t n
        cdef Py_ssize_t i
        cdef list result = []
        _fold_header_name(name, buf, &n)
        for i in range(self._n):
            if _wire_is(self._names[i], buf, n):
                result.append(_bare_str(self._values[i], 2))
        return result

    def unsafe_getlist(self, bytes name not None):
        cdef bytes key = name
        cdef char buf[HEADER_NAME_STACK]
        cdef const char* src = PyBytes_AS_STRING(key)
        cdef Py_ssize_t n = PyBytes_GET_SIZE(key)
        cdef list result = []
        cdef Py_ssize_t i
        if n >= HEADER_NAME_STACK:
            return result
        _lower_copy(buf, src, <size_t>n)
        for i in range(self._n):
            if _wire_is(self._names[i], buf, n):
                result.append(_bare_bytes(self._values[i], 2))
        return result

    def copy(self):
        """Return a shallow copy of these headers without re-validating."""
        cdef Headers out = Headers.__new__(Headers)
        cdef Py_ssize_t n = self._n
        out._names = self._names[:n]
        out._values = self._values[:n]
        out._n = n
        return out

    def __copy__(self):
        return self.copy()

    def __deepcopy__(self, memo):
        return self.copy()

    def merge(self, Headers other not None):
        """Replace any header present in `other`, preserving multi-value entries."""
        cdef Py_ssize_t old_n = self._n
        cdef Py_ssize_t on = other._n
        cdef Py_ssize_t i, j, w
        cdef object name, oname
        cdef bint hit
        if other is self or on == 0:
            return
        w = 0
        for i in range(old_n):
            name = self._names[i]
            hit = False
            for j in range(on):
                oname = other._names[j]
                if name is oname or name == oname:
                    hit = True
                    break
            if not hit:
                if w != i:
                    self._names[w] = name
                    self._values[w] = self._values[i]
                w += 1
        self._n = w
        for j in range(on):
            self._store_at(self._n, other._names[j], other._values[j])
            self._n += 1
        for i in range(self._n, old_n):
            self._names[i] = None
            self._values[i] = None

    def remove(self, str name not None):
        cdef char buf[HEADER_NAME_STACK]
        cdef Py_ssize_t n
        _fold_header_name(name, buf, &n)
        self._n = self._compact_except_lower(buf, n)

    def unsafe_remove(self, bytes name not None):
        self.c_remove(name)

    def items(self):
        return [
            (_bare_str(self._names[i], 2), _bare_str(self._values[i], 2))
            for i in range(self._n)
        ]

    def unsafe_items(self):
        return [
            (_bare_bytes(self._names[i], 2), _bare_bytes(self._values[i], 2))
            for i in range(self._n)
        ]

    def __contains__(self, name):
        cdef char buf[HEADER_NAME_STACK]
        cdef Py_ssize_t n
        try:
            _fold_header_name(name, buf, &n)
        except (TypeError, ValueError):
            return False
        return self._find_lower(buf, n) >= 0

    def __bool__(self):
        return self._n != 0

    def __len__(self):
        cdef set seen = set()
        cdef Py_ssize_t i
        for i in range(self._n):
            seen.add(self._names[i])
        return len(seen)

    def __repr__(self):
        return f"Headers({self.items()!r})"
