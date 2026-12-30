# cython: language_level=3, boundscheck=False, wraparound=False, cdivision=True, freethreading_compatible=True
# cython: auto_pickle=False
"""Typed markup core for ``stario.markup``.

Four types live here:

- ``SafeString``: trusted markup, inserted verbatim.
- ``Attrs``: a trusted attribute fragment that starts with a space.
- ``Element``: one built element. Only ``Tag.__call__`` makes these: the type
  has no ``__new__`` for Python code, so every element in a tree holds
  validated, escaped attributes.
- ``Tag``: the element factory (``h.Div``, ``svg.Circle``, ...).

``Tag.__call__`` checks every argument once, at the call site. It writes the
attributes into one string and stores the children as a tuple: the call's own
argument tuple (skipping leading ``Attrs``), or a slice of it when a mapping
came first. No list is
built, and an element never keeps an attribute mapping alive.

``render`` and ``render_bytes`` walk a tree depth-first into one UTF-8 buffer
(on the stack first, then on the heap) and escape text while they copy.

The Python modules ``stario.markup.types``, ``.tag``, ``.render``, ``.escape``
and ``.attributes`` re-export from here. The ``@baked`` slot types
(``BakeSlot``, ``AttrSlot``, ``RawSlot``) and ``validate_attribute_key`` stay
in Python and are bound on first use, so the two packages can import each
other.
"""

import re
from html import unescape as _html_unescape

cimport cython
from cpython.list cimport PyList_Append, PyList_GET_ITEM, PyList_GET_SIZE
from cpython.mem cimport PyMem_Free, PyMem_Malloc, PyMem_Realloc
from cpython.object cimport PyObject
from cpython.ref cimport Py_DECREF, Py_INCREF, Py_XDECREF
from cpython.tuple cimport PyTuple_GET_ITEM, PyTuple_GET_SIZE
from libc.string cimport memcmp, memcpy, memset

from stario.exceptions import StarioError

cdef extern from "Python.h":
    Py_ssize_t PY_SSIZE_T_MAX
    ctypedef unsigned short Py_UCS2
    int PyUnicode_KIND(object o)
    void* PyUnicode_DATA(object o)
    Py_ssize_t PyUnicode_GET_LENGTH(object o)
    unsigned int PyUnicode_MAX_CHAR_VALUE(object o)
    bint PyUnicode_IS_ASCII(object o)
    object PyUnicode_New(Py_ssize_t size, unsigned int maxchar)
    int PyUnicode_1BYTE_KIND
    int PyUnicode_2BYTE_KIND
    Py_UCS4 PyUnicode_READ(int kind, const void* data, Py_ssize_t index)
    Py_UCS4 PyUnicode_READ_CHAR(object o, Py_ssize_t index)
    void PyUnicode_WRITE(int kind, void* data, Py_ssize_t index, Py_UCS4 value)
    Py_ssize_t PyUnicode_CopyCharacters(object to, Py_ssize_t to_start, object frm, Py_ssize_t from_start, Py_ssize_t how_many) except -1
    const char* PyUnicode_AsUTF8AndSize(object o, Py_ssize_t* size) except NULL
    object PyUnicode_DecodeUTF8(const char* s, Py_ssize_t size, const char* errors)
    object PyBytes_FromStringAndSize(const char* v, Py_ssize_t len)
    object PyUnicode_AsUTF8String(object o)
    object PyUnicode_FromObject(object o)
    Py_ssize_t PyDict_Size(object d)

cdef extern from *:
    """
    #include <Python.h>
    /* stario_immortalize, stario_shared_str: the shared rules for objects
       every thread reads (docs/free-threading.md, "Shared markup objects
       are immortal"). Every element holds a reference to its Tag, so
       without them each thread building `h.Td(...)` writes the shared
       `h.Td` twice per element. */
    #include "stario_immortal.h"

    /* Take a ready type's constructor away from Python code: the effect of
       Py_TPFLAGS_DISALLOW_INSTANTIATION, which only PyType_Ready reads.
       This module calls the type's tp_new function directly, so it can
       still build instances. Without a tp_new, object.__new__(T) refuses
       too ("is not safe"). */
    static int stario_disallow_instantiation(PyObject* t) {
        PyTypeObject* tp = (PyTypeObject*)t;
        PyObject* dict = PyType_GetDict(tp);
        if (dict == NULL) {
            return -1;
        }
        if (PyDict_GetItemString(dict, "__new__") != NULL
                && PyDict_DelItemString(dict, "__new__") < 0) {
            Py_DECREF(dict);
            return -1;
        }
        Py_DECREF(dict);
        tp->tp_new = NULL;
        /* Cython also gives the type a vectorcall constructor that calls
           its tp_new function directly: drop it, so a call goes through
           type_call and finds no tp_new. */
        tp->tp_vectorcall = NULL;
        PyType_Modified(tp);
        return 0;
    }

    /* d[key] as a new reference: 1 found, 0 absent, -1 error. A plain
       PyDict_GetItem returns a borrowed pointer, which another thread can
       free before the caller takes its own reference (free threading). */
    static int stario_dict_get_ref(PyObject* d, PyObject* key, PyObject** out) {
        return PyDict_GetItemRef(d, key, out);
    }

    /* Bytes that text escaping rewrites: & < > */
    static const unsigned char stario_text_escape[256] = {
        ['&'] = 1, ['<'] = 1, ['>'] = 1,
    };

    /* Bytes each character adds when escaped, per mode (ESC_TEXT,
       ESC_DQUOTE, ESC_SQUOTE, ESC_SAFE): a table sum, so the scan of clean
       text has no branches and the compiler can vectorise it. */
    static const unsigned char stario_escape_extra[4][256] = {
        {[38] = 4, [60] = 3, [62] = 3},             /* & < > */
        {[38] = 4, [60] = 3, [62] = 3, [34] = 5},   /* and " */
        {[38] = 4, [60] = 3, [62] = 3, [39] = 4},   /* and ' */
        {[60] = 3, [62] = 3, [34] = 5},             /* " < > (& stays) */
    };

    /* A clean prefix of p[0:n] (bytes: Latin-1 or UTF-8): n when nothing
       in it needs escaping in `mode`, else a length at or before the first
       byte that does (the start of the 8-byte step that holds it; callers
       rescan from there). Eight bytes a step (SWAR), two exact zero-byte
       tests per step: < and > differ in bit 1 only, so (x | 0x02) ^ 0x3e
       is zero for both; & is x ^ 0x26, and its partner in the quote modes
       differs in one bit too (" is 0x22, ' is 0x27). ESC_SAFE tests " alone
       (x ^ 0x22). The tail goes byte by byte. */
    static inline Py_ssize_t stario_clean_run_mode(const unsigned char* p,
                                                   Py_ssize_t n, int mode) {
        const uint64_t ones = 0x0101010101010101ULL;
        const uint64_t highs = 0x8080808080808080ULL;
        const uint64_t amp_or = ones * (mode == 1 ? 0x04 : mode == 2 ? 0x01 : 0x00);
        const uint64_t amp_eq = ones * (mode == 2 ? 0x27 : mode == 3 ? 0x22 : 0x26);
        const unsigned char* table = stario_escape_extra[mode];
        Py_ssize_t i = 0;
        uint64_t x, a, g;
        for (; i + 8 <= n; i += 8) {
            memcpy(&x, p + i, 8);
            a = (x | amp_or) ^ amp_eq;
            g = (x | (ones * 0x02)) ^ (ones * 0x3e);
            if ((((a - ones) & ~a) | ((g - ones) & ~g)) & highs) {
                return i;  /* the run ends somewhere in these 8 bytes */
            }
        }
        for (; i < n; i++) {
            if (table[p[i]]) {
                break;
            }
        }
        return i;
    }

    /* The run with no & < or > (text escaping). */
    static inline Py_ssize_t stario_clean_run(const unsigned char* p, Py_ssize_t n) {
        return stario_clean_run_mode(p, n, 0);
    }

    /* One character below 0x80 into d, escaped when `esc` and it is
       & < or >; returns the bytes written. */
    static inline Py_ssize_t stario_put_ascii(char* d, unsigned int c, int esc) {
        if (esc && stario_text_escape[c]) {
            if (c == 38) {
                memcpy(d, "&amp;", 5);
                return 5;
            }
            memcpy(d, c == 60 ? "&lt;" : "&gt;", 4);
            return 4;
        }
        d[0] = (char)c;
        return 1;
    }

    /* UTF-8 of the n characters at p (a str's data, of `kind`) into d,
       escaping & < > when `esc`. d needs room for 5 bytes per character
       when escaping, else `kind + 1` (at most 2, 3 or 4 bytes each).
       Returns the bytes written, or -1 for a surrogate (which UTF-8
       cannot encode: the caller lets CPython's encoder raise). This
       replaces PyUnicode_AsUTF8AndSize for text that is not ASCII, which
       allocates a UTF-8 copy and keeps it on the str. */
    static Py_ssize_t stario_utf8_into(char* d, int kind, const void* p,
                                       Py_ssize_t n, int esc) {
        Py_ssize_t i, w = 0;
        Py_UCS4 c;
        if (kind == PyUnicode_1BYTE_KIND) {
            const Py_UCS1* s = (const Py_UCS1*)p;
            for (i = 0; i < n; i++) {
                c = s[i];
                if (c < 0x80) {
                    w += stario_put_ascii(d + w, c, esc);
                } else {
                    d[w] = (char)(0xC0 | (c >> 6));
                    d[w + 1] = (char)(0x80 | (c & 0x3F));
                    w += 2;
                }
            }
            return w;
        }
        for (i = 0; i < n; i++) {
            c = kind == PyUnicode_2BYTE_KIND ? ((const Py_UCS2*)p)[i]
                                             : ((const Py_UCS4*)p)[i];
            if (c < 0x80) {
                w += stario_put_ascii(d + w, c, esc);
            } else if (c < 0x800) {
                d[w] = (char)(0xC0 | (c >> 6));
                d[w + 1] = (char)(0x80 | (c & 0x3F));
                w += 2;
            } else if (c < 0x10000) {
                if (c >= 0xD800 && c <= 0xDFFF) {
                    return -1;
                }
                d[w] = (char)(0xE0 | (c >> 12));
                d[w + 1] = (char)(0x80 | ((c >> 6) & 0x3F));
                d[w + 2] = (char)(0x80 | (c & 0x3F));
                w += 3;
            } else {
                d[w] = (char)(0xF0 | (c >> 18));
                d[w + 1] = (char)(0x80 | ((c >> 12) & 0x3F));
                d[w + 2] = (char)(0x80 | ((c >> 6) & 0x3F));
                d[w + 3] = (char)(0x80 | (c & 0x3F));
                w += 4;
            }
        }
        return w;
    }

    /* type(o) as a borrowed pointer: Cython's type(o) takes a reference,
       a refcount write on the type for every argument or node. */
    #define stario_type(o) ((PyObject*)Py_TYPE(o))

    /* A cache key tuple (new reference): on free-threaded builds an
       immortal private copy with interned exact str elements, because the
       dict increfs a stored key and its items while comparing a lookup key
       against it. The caller's tuple may be shared (classes(*t) passes `t`
       itself). */
    static PyObject* stario_shared_tuple(PyObject* t) {
    #ifdef Py_GIL_DISABLED
        PyObject* copy;
        Py_ssize_t i, n;
        n = PyTuple_GET_SIZE(t);
        if (_Py_IsImmortal(t)) {
            int all_immortal = 1;
            for (i = 0; i < n; i++) {
                PyObject* item = PyTuple_GET_ITEM(t, i);
                if (PyUnicode_CheckExact(item) && !_Py_IsImmortal(item)) {
                    all_immortal = 0;
                    break;
                }
            }
            if (all_immortal) {
                return Py_NewRef(t);
            }
        }
        copy = PyTuple_New(n);
        if (copy == NULL) {
            return NULL;
        }
        for (i = 0; i < n; i++) {
            PyObject* item = PyTuple_GET_ITEM(t, i);
            PyObject* elem;
            if (PyUnicode_CheckExact(item)) {
                elem = stario_shared_str(item);
                if (elem == NULL) {
                    Py_DECREF(copy);
                    return NULL;
                }
            } else {
                elem = Py_NewRef(item);
            }
            PyTuple_SET_ITEM(copy, i, elem);
        }
        stario_immortalize(copy);
        return copy;
    #else
        return Py_NewRef(t);
    #endif
    }

    /* A new dict for a cache that every thread reads: immortal on
       free-threaded builds (Cython increfs a module-level object each time
       it reads one). Made immortal here, while it is uniquely referenced. */
    static PyObject* stario_shared_dict(void) {
        PyObject* d = PyDict_New();
        if (d != NULL) {
            stario_immortalize(d);
        }
        return d;
    }
    """
    int stario_disallow_instantiation(object t) except -1
    int stario_dict_get_ref(object d, object key, PyObject** out) except -1
    const unsigned char stario_text_escape[256]
    const unsigned char stario_escape_extra[4][256]
    Py_ssize_t stario_clean_run(const unsigned char* p, Py_ssize_t n) nogil
    Py_ssize_t stario_clean_run_mode(const unsigned char* p, Py_ssize_t n, int mode) nogil
    Py_ssize_t stario_utf8_into(char* d, int kind, const void* p, Py_ssize_t n, int esc) nogil
    PyObject* stario_type(PyObject* o)
    int STARIO_FREE_THREADED
    int stario_immortalize(object op)
    int stario_immortalize_owned(object op)
    object stario_shared_str(object s)
    object stario_shared_tuple(object t)
    object stario_shared_dict()


# ---------------------------------------------------------------------------
# Python symbols, bound on first use (see the module docstring).

from threading import Lock as _Lock

cdef extern from "stario_atomic.h":
    int stario_flag_get(int* flag) noexcept nogil
    void stario_flag_set(int* flag, int value) noexcept nogil

cdef object _BakeSlot = None
cdef object _AttrSlot = None
cdef object _RawSlot = None
cdef object _slot_name = None
cdef object _validate_attribute_key = None
cdef object _styles_checked_fn = None
cdef object _Mapping = None
cdef object _bind_lock = _Lock()
cdef int _bound = 0
cdef int _styles_bound = 0

# Validated attribute names: str -> str, so the hot path is one dict lookup.
# Bounded by refusing new entries past the cap, never by clearing: a clear
# in place could free a key another thread is still reading (free-threaded
# builds), and the dict object itself is never replaced for the same reason.
# Free-threaded builds store immortal entries (stario_shared_str), and the
# cache dicts are immortal too: Cython increfs a module-level object each
# time it reads one, and every thread reads these on every call.
cdef dict _VALID_KEYS = <dict>stario_shared_dict()
_VALID_KEYS[stario_shared_str("data")] = stario_shared_str("data")
_VALID_KEYS[stario_shared_str("aria")] = stario_shared_str("aria")
cdef int _VALID_KEYS_MAX = 4096
# Cache entries live as long as the process (and are immortal on
# free-threaded builds), so a cap on their number alone does not bound the
# memory: a name or class list from user data could be megabytes, and 1024
# such entries would pin gigabytes. Only short strings are remembered;
# longer ones validate or render on every call.
cdef Py_ssize_t _CACHE_MAX_LEN = 256
cdef Py_ssize_t _CLASSES_CACHE_MAX_LEN = 1024

# Rendered ``class`` fragments keyed by token tuples of str / None / False
# (Tailwind lists repeat). Same bound rule. ``stario.markup.attributes`` exposes the dict.
cdef dict _classes_cache = <dict>stario_shared_dict()
classes_cache = _classes_cache
CLASSES_CACHE_MAX = 1024
cdef Py_ssize_t _CLASSES_CACHE_MAX = 1024

cdef object _TAG_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9-]*$")
cdef frozenset _EMPTY_MODES = frozenset({"normal", "void", "self_closing_when_empty"})

cdef enum:
    _MAX_DEPTH = 1000
    _STACK_BUF = 4096
    _MAX_PAIRS = 24
    _TEXT_CHUNK = 8192

cdef void _bind():
    """Bind the Python symbols once (thread-safe on free-threaded builds)."""
    global _BakeSlot, _AttrSlot, _RawSlot, _slot_name
    global _validate_attribute_key, _Mapping, _bound
    if stario_flag_get(&_bound):
        return
    with _bind_lock:
        if stario_flag_get(&_bound):
            return
        from collections.abc import Mapping
        from stario.markup.escape import _validate_attribute_key as validate_attribute_key
        from stario.markup.slots import AttrSlot, BakeSlot, RawSlot, slot_name
        _BakeSlot = BakeSlot
        _AttrSlot = AttrSlot
        _RawSlot = RawSlot
        _slot_name = slot_name
        _validate_attribute_key = validate_attribute_key
        _Mapping = Mapping
        stario_flag_set(&_bound, 1)


# ---------------------------------------------------------------------------
# Escaping

cdef enum:
    ESC_TEXT = 0      # & < >
    ESC_DQUOTE = 1    # & < > "
    ESC_SQUOTE = 2    # & < > '
    ESC_SAFE = 3      # " < > (a SafeString attribute value: & stays)


cdef object _escape_1byte(object s, int mode):
    """Escape a Latin-1 / ASCII ``str`` in one C pass; same object if clean."""
    cdef const unsigned char* src = <const unsigned char*>PyUnicode_DATA(s)
    cdef Py_ssize_t n = PyUnicode_GET_LENGTH(s)
    cdef Py_ssize_t i
    cdef Py_ssize_t extra = 0
    cdef Py_ssize_t w = 0
    cdef unsigned char c
    cdef unsigned char quote = 34 if (mode == ESC_DQUOTE or mode == ESC_SAFE) else (39 if mode == ESC_SQUOTE else 0)
    cdef const unsigned char* table = stario_escape_extra[mode]
    cdef unsigned char* dst
    cdef object out
    # The clean prefix eight bytes at a time; most values are all prefix.
    cdef Py_ssize_t k = stario_clean_run_mode(src, n, mode)
    if k == n:
        return s
    for i in range(k, n):
        extra += table[src[i]]
    if extra > PY_SSIZE_T_MAX - n:
        raise MemoryError()
    out = PyUnicode_New(n + extra, PyUnicode_MAX_CHAR_VALUE(s))
    dst = <unsigned char*>PyUnicode_DATA(out)
    memcpy(dst, src, k)
    w = k
    for i in range(k, n):
        c = src[i]
        if c == 38 and mode != ESC_SAFE:
            dst[w] = 38; dst[w + 1] = 97; dst[w + 2] = 109; dst[w + 3] = 112; dst[w + 4] = 59
            w += 5
        elif c == 60:
            dst[w] = 38; dst[w + 1] = 108; dst[w + 2] = 116; dst[w + 3] = 59
            w += 4
        elif c == 62:
            dst[w] = 38; dst[w + 1] = 103; dst[w + 2] = 116; dst[w + 3] = 59
            w += 4
        elif c == 34 and quote == 34:
            dst[w] = 38; dst[w + 1] = 113; dst[w + 2] = 117; dst[w + 3] = 111
            dst[w + 4] = 116; dst[w + 5] = 59
            w += 6
        elif c == 39 and quote == 39:
            dst[w] = 38; dst[w + 1] = 35; dst[w + 2] = 51; dst[w + 3] = 57; dst[w + 4] = 59
            w += 5
        else:
            dst[w] = c
            w += 1
    return out


cdef object _escape_wide(object s, int mode):
    """Escape a 2-byte or 4-byte kind ``str`` in one C pass; same object if clean."""
    cdef int kind = PyUnicode_KIND(s)
    cdef const void* src = PyUnicode_DATA(s)
    cdef Py_ssize_t n = PyUnicode_GET_LENGTH(s)
    cdef Py_ssize_t i
    cdef Py_ssize_t extra = 0
    cdef Py_ssize_t w = 0
    cdef Py_UCS4 c
    cdef Py_UCS4 quote = 34 if (mode == ESC_DQUOTE or mode == ESC_SAFE) else (39 if mode == ESC_SQUOTE else 0)
    cdef const unsigned char* table = stario_escape_extra[mode]
    cdef const Py_UCS2* src2
    cdef const Py_UCS4* src4
    cdef void* dst
    cdef object out
    # One loop per kind, so neither reads through the kind switch; only
    # characters below 0x80 can need escaping.
    if kind == PyUnicode_2BYTE_KIND:
        src2 = <const Py_UCS2*>src
        for i in range(n):
            if src2[i] < 128:
                extra += table[src2[i]]
    else:
        src4 = <const Py_UCS4*>src
        for i in range(n):
            if src4[i] < 128:
                extra += table[src4[i]]
    if extra == 0:
        return s
    if extra > PY_SSIZE_T_MAX - n:
        raise MemoryError()
    out = PyUnicode_New(n + extra, PyUnicode_MAX_CHAR_VALUE(s))
    dst = PyUnicode_DATA(out)
    for i in range(n):
        c = PyUnicode_READ(kind, src, i)
        if c == 38 and mode != ESC_SAFE:
            PyUnicode_WRITE(kind, dst, w, 38); PyUnicode_WRITE(kind, dst, w + 1, 97)
            PyUnicode_WRITE(kind, dst, w + 2, 109); PyUnicode_WRITE(kind, dst, w + 3, 112)
            PyUnicode_WRITE(kind, dst, w + 4, 59)
            w += 5
        elif c == 60:
            PyUnicode_WRITE(kind, dst, w, 38); PyUnicode_WRITE(kind, dst, w + 1, 108)
            PyUnicode_WRITE(kind, dst, w + 2, 116); PyUnicode_WRITE(kind, dst, w + 3, 59)
            w += 4
        elif c == 62:
            PyUnicode_WRITE(kind, dst, w, 38); PyUnicode_WRITE(kind, dst, w + 1, 103)
            PyUnicode_WRITE(kind, dst, w + 2, 116); PyUnicode_WRITE(kind, dst, w + 3, 59)
            w += 4
        elif c == 34 and quote == 34:
            PyUnicode_WRITE(kind, dst, w, 38); PyUnicode_WRITE(kind, dst, w + 1, 113)
            PyUnicode_WRITE(kind, dst, w + 2, 117); PyUnicode_WRITE(kind, dst, w + 3, 111)
            PyUnicode_WRITE(kind, dst, w + 4, 116); PyUnicode_WRITE(kind, dst, w + 5, 59)
            w += 6
        elif c == 39 and quote == 39:
            PyUnicode_WRITE(kind, dst, w, 38); PyUnicode_WRITE(kind, dst, w + 1, 35)
            PyUnicode_WRITE(kind, dst, w + 2, 51); PyUnicode_WRITE(kind, dst, w + 3, 57)
            PyUnicode_WRITE(kind, dst, w + 4, 59)
            w += 5
        else:
            PyUnicode_WRITE(kind, dst, w, c)
            w += 1
    return out


cdef inline object c_escape_text(object s):
    if PyUnicode_KIND(s) == PyUnicode_1BYTE_KIND:
        return _escape_1byte(s, ESC_TEXT)
    return _escape_wide(s, ESC_TEXT)


cdef inline object c_escape_attr(object s):
    if PyUnicode_KIND(s) == PyUnicode_1BYTE_KIND:
        return _escape_1byte(s, ESC_DQUOTE)
    return _escape_wide(s, ESC_DQUOTE)


cdef inline object c_escape_sq_attr(object s):
    if PyUnicode_KIND(s) == PyUnicode_1BYTE_KIND:
        return _escape_1byte(s, ESC_SQUOTE)
    return _escape_wide(s, ESC_SQUOTE)


def escape_text(str s not None):
    """Escape `&`, `<`, `>` for text nodes (quotes stay literal).

    Returns the same object when nothing needs escaping; text nodes are
    mostly clean user copy, so no cache is kept.
    """
    return c_escape_text(s)


def escape_attribute_value(str s not None):
    """Escape for double-quoted attribute values.

    Single quotes stay literal: stario always emits attribute values inside
    double quotes, so only `&`, `<`, `>`, and `"` need escaping. This
    keeps Datastar/JS expressions with string literals readable on the wire.
    """
    return c_escape_attr(s)


def escape_sq_attribute_value(str s not None):
    """Escape for single-quoted attribute values (`'`, `&`, `<`, `>`).

    Use when the value is JSON or other text that already contains double
    quotes, so the attribute can be wrapped in single quotes on the wire.
    """
    return c_escape_sq_attr(s)


def check_raw_text(str text not None, str tag not None):
    """Raise if ``text`` could end a raw-text element named ``tag`` early."""
    _check_raw_text(text, tag)


cdef int _check_raw_text(object text, object tag) except -1:
    # Most code has no "</" and no "<!--": two C scans, no copy.
    if "</" not in text and "<!--" not in text:
        return 0
    cdef object lowered = text.lower()
    cdef object name = tag.lower()  # Tag("SCRIPT", raw_text=True) ends at "</script" too
    cdef bint script = name == "script"
    if f"</{name}" in lowered or (script and "<!--" in lowered):
        raise StarioError(
            f"Text inside <{tag}> would end the element early",
            context={"tag": tag, "text": text[:100]},
            help_text=(
                f"Raw text in <{tag}> is sent verbatim, so it must "
                f"not contain '</{tag}'"
                + (" or '<!--'" if script else "")
                + ". For JSON data use stario.json.dumps_script(value). "
                "Pass a SafeString if you control the bytes."
            ),
            example='h.Script("const tag = \'<\\\\/script>\';")',
        )
    return 0


# ---------------------------------------------------------------------------
# Value types

cdef inline str _as_str(object value, str owner):
    """``value`` as an exact ``str``; a ``str`` subclass (``markupsafe.Markup``) is copied."""
    if type(value) is str:
        return value
    if isinstance(value, str):
        return PyUnicode_FromObject(value)
    raise TypeError(f"{owner} takes a str, not {type(value).__name__}")


cdef inline bint _is_html_space(Py_UCS4 c) noexcept:
    """The ASCII whitespace that HTML allows between attributes."""
    return c == 32 or c == 9 or c == 10 or c == 12 or c == 13


# The first docstring lines ("Name(args)", "--" at column 0, a blank line)
# are CPython's signature block: they give inspect.signature(SafeString),
# which a cdef class with only __cinit__ has no other way to show.
@cython.final
@cython.no_gc
@cython.freelist(256)
cdef class SafeString:
    """SafeString(rendered)
--

    Markup inserted verbatim into rendered HTML (no escaping).

    Immutable. Only a ``str`` is accepted (a ``str`` subclass is copied to a
    plain ``str``): a number or ``None`` is a ``TypeError`` here, at the call
    that made it.
    """

    cdef readonly str rendered
    __match_args__ = ("rendered",)

    def __cinit__(self, rendered):
        self.rendered = _as_str(rendered, "SafeString")

    def __repr__(self):
        return f"SafeString({self.rendered!r})"

    def __eq__(self, other):
        if type(other) is SafeString:
            return self.rendered == (<SafeString>other).rendered
        return NotImplemented

    def __hash__(self):
        return hash(self.rendered)

    def __reduce__(self):
        return (SafeString, (self.rendered,))


cdef object _UNCHECKED_ATTRS = object()
stario_immortalize(_UNCHECKED_ATTRS)


@cython.final
@cython.no_gc
@cython.freelist(256)
cdef class Attrs:
    """Attrs(rendered)
--

    Trusted, pre-rendered opening-tag attributes, including leading spaces.

    Immutable. The fragment must be empty or start with whitespace, because
    it goes straight after the tag name: ``Attrs('id="x"')`` would render
    ``<divid="x">``.
    """

    cdef readonly str rendered
    __match_args__ = ("rendered",)

    def __cinit__(self, rendered):
        if rendered is _UNCHECKED_ATTRS:
            return
        cdef str text = _as_str(rendered, "Attrs")
        if PyUnicode_GET_LENGTH(text) and not _is_html_space(PyUnicode_READ_CHAR(text, 0)):
            raise StarioError(
                "Attrs fragments must start with a space",
                context={"rendered": text[:100]},
                help_text=(
                    "An Attrs fragment goes straight after the tag name, so it "
                    "must be empty or begin with whitespace."
                ),
                example="Attrs(' data-x=\"1\"')",
            )
        self.rendered = text

    def __repr__(self):
        return f"Attrs({self.rendered!r})"

    def __eq__(self, other):
        if type(other) is Attrs:
            return self.rendered == (<Attrs>other).rendered
        return NotImplemented

    def __hash__(self):
        return hash(self.rendered)

    def __reduce__(self):
        return (Attrs, (self.rendered,))


cdef inline Attrs _attrs_unchecked(str text):
    cdef Attrs out = Attrs.__new__(Attrs, _UNCHECKED_ATTRS)
    out.rendered = text
    return out


cdef inline SafeString _safe(str s):
    return SafeString.__new__(SafeString, s)


def shared_str(text):
    """``text`` for code that every thread reads (``@baked`` static segments).

    On free-threaded builds an interned copy, which is immortal there, so
    loading it writes no refcount; it is never freed. With the GIL, ``text``.
    """
    return stario_shared_str(_as_str(text, "shared_str"))


def shared_safe_string(rendered):
    """A ``SafeString`` that every call returns (``@baked`` without parameters).

    On free-threaded builds it is immortal and holds an interned copy of
    ``rendered``, so threads returning it write no refcount; it is never
    freed. With the GIL it is a plain ``SafeString``.
    """
    cdef SafeString s = SafeString.__new__(
        SafeString, stario_shared_str(_as_str(rendered, "SafeString"))
    )
    stario_immortalize(s)
    return s


# ---------------------------------------------------------------------------
# Errors shared by Tag.__call__ and render

cdef object _unfilled_slot_name(object node):
    if type(node) is _BakeSlot:
        return _slot_name(node)
    for part in node.parts:
        if type(part) is _BakeSlot:
            return _slot_name(part)
    return "?"


cdef object _bad_node_error(object node):
    """The error for a value that is not markup (same text at build and render)."""
    cdef object node_type = type(node)
    if node_type is _BakeSlot or node_type is _RawSlot:
        return StarioError(
            "Unfilled @baked slot in render tree",
            context={"slot_name": _unfilled_slot_name(node)},
            help_text="Call the baked function to substitute slots, then render the returned fragment.",
            example=(
                "@baked\n"
                "def layout(title, body):\n"
                "    return h.Div(h.Title(title), body)\n\n"
                "render(layout('Hi', h.P('x')))"
            ),
        )
    if isinstance(node, Tag):
        return StarioError(
            "Cannot render a Tag object directly",
            context={"tag": repr(node)},
            help_text="Call the tag first to create an element, e.g. use h.Div() instead of Div.",
            example='render(h.Div("Hello"))',
        )
    if node_type is bool:
        return StarioError(
            "Boolean values are not valid HTML child content",
            context={"node_value": str(node)},
            help_text="Use a conditional to include or omit content, or convert the value to text explicitly with str(...).",
            example='h.P("enabled" if is_enabled else "disabled")',
        )
    if node_type is tuple:
        return StarioError(
            "Cannot render a tuple as HTML content",
            context={"node_value": str(node)[:100]},
            help_text=(
                "A tuple is not markup. Unpack it into children (h.Li(*row)) "
                "or convert each item to text; only elements built by h.* "
                "render as tags."
            ),
            example="h.Ul(*[h.Li(str(cell)) for cell in row])",
        )
    return StarioError(
        f"Cannot render element of type {node_type.__name__}",
        context={
            "node_type": node_type.__name__,
            "node_value": str(node)[:100],
        },
        help_text="Only str, int, float, SafeString, lists, and elements built by h.* can be rendered.",
        example="h.Div(str(my_object))",
    )


cdef object _bad_child_error(object node, object parent):
    """``_bad_node_error`` raised by a tag call.

    The context names the tag that got the child (``parent``) and the
    child's type. ``error.stario_child_kind`` lets ``@baked`` explain the
    error in its own terms; it is an attribute, not context, so users never
    see it.
    """
    cdef object error = _bad_node_error(node)
    cdef object node_type = type(node)
    if node_type is bool:
        kind = "bool"
    elif isinstance(node, Tag):
        kind = "tag"
    elif node_type is tuple:
        kind = "tuple"
    else:
        kind = "other"
    error.context["parent"] = parent
    error.context["node_type"] = node_type.__name__
    error.stario_child_kind = kind
    return error


cdef object _unfilled_attr_slot_error(object part):
    return StarioError(
        "Unfilled @baked attribute slot in render tree",
        context={"attribute": part.key, "slot_name": part.name},
        help_text="Elements with parameter-held attributes only exist inside @baked builders. Call the baked function to substitute slots, then render the returned fragment.",
        example=(
            "@baked\n"
            "def link(href, label):\n"
            "    return h.A({'href': href}, label)\n\n"
            "render(link('/docs', 'Docs'))"
        ),
    )


# ---------------------------------------------------------------------------
# Attribute names and values

def _valid_key_cache_size():
    """Entries in the attribute-name cache (tests check it stops at the cap)."""
    return len(_VALID_KEYS)


def validate_attribute_key_fast(object raw_key):
    """Lock-free cached attribute key validation for Python callers."""
    _bind()
    return _valid_key(raw_key)


cdef inline object _valid_key(object raw_key):
    """The validated attribute name: one dict hit, else the Python validator."""
    cdef PyObject* hit
    cdef object key
    if type(raw_key) is str and stario_dict_get_ref(_VALID_KEYS, raw_key, &hit):
        key = <object>hit
        Py_DECREF(key)  # ``key`` holds its own reference now
        return key
    key = _validate_attribute_key(raw_key)
    if len(_VALID_KEYS) < _VALID_KEYS_MAX and PyUnicode_GET_LENGTH(key) <= _CACHE_MAX_LEN:
        # setdefault: the first insert wins and is never replaced, so no
        # reader can see an entry freed under it.
        key = stario_shared_str(key)
        key = _VALID_KEYS.setdefault(key, key)
    return key


cdef object _bad_attr_value_error(object key, object value):
    return StarioError(
        f"Invalid value type for attribute '{key}': {type(value).__name__}",
        context={
            "attribute": key,
            "value_type": type(value).__name__,
            "value": str(value)[:100],
        },
        help_text=(
            "HTML attributes support scalar values only: str, SafeString, int, "
            "float, bool, or None (and classes()/styles() as the value of "
            "'class'/'style'). Use helpers like classes() or styles() "
            "for common formatting."
        ),
        example='h.Div({"id": "main"})',
    )


cdef object _attrs_value_fragment(object key, Attrs value):
    """The fragment of an ``Attrs`` given as the value of ``key``.

    ``{"class": classes("a", "b")}`` renders like ``classes("a", "b")``
    passed to the tag. The fragment must hold exactly one attribute, named
    ``key``; an empty fragment (``Attrs("")``) renders nothing.
    """
    cdef str rendered = value.rendered
    cdef list parsed
    cdef Py_ssize_t n = PyUnicode_GET_LENGTH(rendered)
    cdef Py_ssize_t k = PyUnicode_GET_LENGTH(key)
    if not n:
        return None
    # The shape classes() and styles() write: ' key="..."' with no other
    # quote. A few C checks; anything else goes through the full parse.
    if (
        n >= k + 4
        and PyUnicode_READ_CHAR(rendered, 0) == 32
        and PyUnicode_READ_CHAR(rendered, k + 1) == 61  # =
        and PyUnicode_READ_CHAR(rendered, k + 2) == 34  # "
        and PyUnicode_READ_CHAR(rendered, n - 1) == 34
        and rendered.startswith(key, 1)
        and rendered.find('"', k + 3) == n - 1
    ):
        return rendered
    parsed = _parse_attrs(rendered)
    if len(parsed) == 1 and parsed[0][0] == key:
        return rendered
    raise StarioError(
        f"The value of attribute '{key}' is an Attrs fragment for other attributes",
        context={"attribute": key, "value": rendered[:100]},
        help_text=(
            "An Attrs value inside a mapping must render that one attribute, "
            "as classes() does for 'class' and styles() for 'style'. Pass any "
            "other Attrs fragment to the tag as its own argument."
        ),
        example='h.Div({"id": "card"}, fragment, "text")',
    )


cdef object _safe_attr_text(object s):
    """A ``SafeString`` in an attribute value: ``"`` ``<`` ``>`` escaped.

    ``&`` stays, so entities the author wrote (``&nbsp;``, ``&#39;``) keep
    their meaning. A ``"`` can no longer end the value and start another
    attribute: ``@baked`` output (a ``SafeString``) holds quotes as text.
    ``Attrs`` stays the way to write raw attribute bytes.
    """
    if PyUnicode_KIND(s) == PyUnicode_1BYTE_KIND:
        return _escape_1byte(s, ESC_SAFE)
    return _escape_wide(s, ESC_SAFE)


cdef bint _is_url_key(object key) noexcept:
    """``key`` is ``href``, ``src``, ``action``, ``formaction`` or
    ``xlink:href``, in any ASCII case. C compares only: this runs for every
    ``str`` attribute value."""
    cdef Py_ssize_t n = PyUnicode_GET_LENGTH(key)
    cdef int kind
    cdef const void* text
    cdef const char* want
    cdef Py_ssize_t i
    cdef unsigned int c
    if n == 4:
        want = b"href"
    elif n == 3:
        want = b"src"
    elif n == 6:
        want = b"action"
    elif n == 10:
        c = <unsigned int>PyUnicode_READ_CHAR(key, 0) | 0x20
        if c == 102:  # f
            want = b"formaction"
        elif c == 120:  # x
            want = b"xlink:href"
        else:
            return False
    else:
        return False
    kind = PyUnicode_KIND(key)
    text = PyUnicode_DATA(key)
    for i in range(n):
        c = <unsigned int>PyUnicode_READ(kind, text, i)
        if 65 <= c <= 90:
            c += 32
        if c != <unsigned char>want[i]:
            return False
    return True


cdef inline int _check_url_attr(object key, object value) except -1:
    """Raise for a ``javascript:`` URL in ``href`` / ``src`` / ``action`` /
    ``formaction`` / ``xlink:href``.

    Cheap for the common case: another key returns after a few C compares,
    and a URL without ``:`` returns at once.
    """
    if not _is_url_key(key):
        return 0
    if ":" not in value:
        return 0
    return _check_url_scheme(key, value)


cdef int _check_url_scheme(object key, object value) except -1:
    """``value`` is the value of a URL key (see ``_is_url_key``)."""
    cdef int kind
    cdef const void* text
    cdef Py_ssize_t i = 0, n, m = 0
    cdef unsigned int c
    cdef char scheme[11]
    # Read the scheme as the URL parser does: controls and spaces in front
    # are dropped, and tabs and newlines anywhere ("java\tscript:").
    kind = PyUnicode_KIND(value)
    text = PyUnicode_DATA(value)
    n = PyUnicode_GET_LENGTH(value)
    while i < n and PyUnicode_READ(kind, text, i) <= 32:
        i += 1
    while i < n:
        c = <unsigned int>PyUnicode_READ(kind, text, i)
        i += 1
        if c == 9 or c == 10 or c == 13:
            continue
        if c == 58:  # ":"
            break
        if 65 <= c <= 90:
            c += 32
        if c < 97 or c > 122 or m == 10:
            return 0  # not a letter, or longer than "javascript": a safe scheme
        scheme[m] = <char>c
        m += 1
    else:
        return 0
    # Only javascript: runs code as this site, and only when the browser
    # navigates to it. Browsers block data: pages at the top level, and no
    # browser runs vbscript: any more, so other schemes pass (mailto:,
    # tel:, app links, a data: download link).
    if m == 10 and memcmp(scheme, b"javascript", 10) == 0:
        raise StarioError(
            f"{key}={value[:40]!r} is a javascript: URL",
            context={"attribute": key, "value": value[:100]},
            help_text=(
                "A javascript: URL runs code as your site when the user "
                "clicks it. Link to a route (ROUTE.href()), check user URLs "
                "for http(s), or pass SafeString(url) when you wrote the URL "
                "yourself."
            ),
            example='h.A({"href": PROFILE.href(user_id=user.id)}, "Profile")',
        )
    return 0


cdef object _attr_fragment(object key, object value):
    """`` key="value"`` for one scalar value, or None to omit (matches ``wire``)."""
    cdef object value_type = type(value)
    if value_type is str:
        _check_url_attr(key, value)  # a javascript: URL runs code on click
        return _pair_string(key, c_escape_attr(value))
    if value_type is SafeString:
        # Finished text, but it still cannot end the quotes (see _safe_attr_text).
        return _pair_string(key, _safe_attr_text((<SafeString>value).rendered))
    if value is True:
        return f" {key}"
    if value is None or value is False:
        return None
    if value_type is int or value_type is float:
        return _pair_string(key, str(value))
    if value_type is Attrs:
        return _attrs_value_fragment(key, value)
    raise _bad_attr_value_error(key, value)


def splice_attribute(str key not None, value):
    """One ``@baked`` whole-value attribute slot (``""`` to omit)."""
    fragment = _attr_fragment(key, value)
    return "" if fragment is None else fragment


cdef struct Pair:
    PyObject* key      # NULL: ``value`` is a pre-rendered Attrs fragment
    PyObject* value    # NULL with a key: bare boolean attribute


cdef inline void _copy_into(object out, Py_ssize_t* w, object s, bint one_byte):
    cdef Py_ssize_t n = PyUnicode_GET_LENGTH(s)
    if one_byte:
        memcpy(<char*>PyUnicode_DATA(out) + w[0], PyUnicode_DATA(s), n)
    else:
        PyUnicode_CopyCharacters(out, w[0], s, 0, n)
    w[0] += n


cdef inline void _put_char(object out, Py_ssize_t* w, Py_UCS4 c, bint one_byte) noexcept:
    if one_byte:
        (<char*>PyUnicode_DATA(out))[w[0]] = <char>c
    else:
        PyUnicode_WRITE(PyUnicode_KIND(out), PyUnicode_DATA(out), w[0], c)
    w[0] += 1


cdef enum:
    _PAIR_OK = 0
    _PAIR_FULL = 1     # more than _MAX_PAIRS: use the list path
    _PAIR_SLOT = 2     # a @baked parameter: use the list path


cdef int _push(Pair* pairs, Py_ssize_t* count, Py_ssize_t* total, unsigned int* maxchar,
               object key, object text) noexcept:
    """Own ``key`` and ``text`` in the next pair; returns ``_PAIR_FULL`` when out of room."""
    cdef unsigned int m
    if count[0] >= _MAX_PAIRS:
        return _PAIR_FULL
    if key is not None:
        Py_INCREF(key)
        pairs[count[0]].key = <PyObject*>key
        total[0] += 1 + PyUnicode_GET_LENGTH(key)
        m = PyUnicode_MAX_CHAR_VALUE(key)
        if m > maxchar[0]:
            maxchar[0] = m
    else:
        pairs[count[0]].key = NULL
    if text is not None:
        Py_INCREF(text)
        pairs[count[0]].value = <PyObject*>text
        total[0] += PyUnicode_GET_LENGTH(text) + (3 if key is not None else 0)
        m = PyUnicode_MAX_CHAR_VALUE(text)
        if m > maxchar[0]:
            maxchar[0] = m
    else:
        pairs[count[0]].value = NULL
    count[0] += 1
    return _PAIR_OK


cdef int _push_value(Pair* pairs, Py_ssize_t* count, Py_ssize_t* total, unsigned int* maxchar,
                     object raw_key, object value) except -1:
    cdef object key
    cdef object fragment
    cdef object value_type = type(value)
    if type(raw_key) is _BakeSlot or value_type is _BakeSlot:
        return _PAIR_SLOT
    key = _valid_key(raw_key)
    if value_type is str:
        _check_url_attr(key, value)
        return _push(pairs, count, total, maxchar, key, c_escape_attr(value))
    if value_type is SafeString:
        return _push(
            pairs, count, total, maxchar, key, _safe_attr_text((<SafeString>value).rendered)
        )
    if value is True:
        return _push(pairs, count, total, maxchar, key, None)
    if value is None or value is False:
        return _PAIR_OK
    if value_type is int or value_type is float:
        return _push(pairs, count, total, maxchar, key, str(value))
    if value_type is Attrs:
        fragment = _attrs_value_fragment(key, value)
        if fragment is None:
            return _PAIR_OK
        return _push(pairs, count, total, maxchar, None, fragment)
    raise _bad_attr_value_error(key, value)


cdef object _pair_string(object key, object text):
    """`` key="text"`` in one allocation."""
    cdef Py_ssize_t nk = PyUnicode_GET_LENGTH(key)
    cdef Py_ssize_t nt = PyUnicode_GET_LENGTH(text)
    cdef unsigned int maxchar = PyUnicode_MAX_CHAR_VALUE(key)
    cdef unsigned int mt = PyUnicode_MAX_CHAR_VALUE(text)
    cdef object out
    cdef char* d
    if mt > maxchar:
        maxchar = mt
    if maxchar < 128:
        maxchar = 127
    out = PyUnicode_New(nk + nt + 4, maxchar)
    if PyUnicode_KIND(out) == PyUnicode_1BYTE_KIND:
        d = <char*>PyUnicode_DATA(out)
        d[0] = 32
        memcpy(d + 1, PyUnicode_DATA(key), nk)
        d[nk + 1] = 61
        d[nk + 2] = 34
        memcpy(d + nk + 3, PyUnicode_DATA(text), nt)
        d[nk + nt + 3] = 34
        return out
    return f' {key}="{text}"'


cdef object _one_pair(object raw_key, object value, bint* fallback):
    """The attribute string for a mapping with exactly one entry."""
    cdef object key
    cdef object value_type = type(value)
    if type(raw_key) is _BakeSlot or value_type is _BakeSlot:
        fallback[0] = True
        return None
    key = _valid_key(raw_key)
    if value_type is str:
        _check_url_attr(key, value)
        return _pair_string(key, c_escape_attr(value))
    if value_type is SafeString:
        return _pair_string(key, _safe_attr_text((<SafeString>value).rendered))
    if value is True:
        return " " + key
    if value is None or value is False:
        return None
    if value_type is int or value_type is float:
        return _pair_string(key, str(value))
    if value_type is Attrs:
        return _attrs_value_fragment(key, value)
    raise _bad_attr_value_error(key, value)


cdef inline bint _is_attr_arg(object arg):
    """What ``Tag.__call__`` takes as attributes: Attrs or a mapping."""
    cdef object arg_type = type(arg)
    if arg_type is Attrs or arg_type is dict:
        return True
    if arg_type is bool or arg_type is tuple or arg_type is str or arg_type is list:
        return False
    return isinstance(arg, _Mapping)


cdef object _attrs_one_string(tuple args, Py_ssize_t end, bint* fallback):
    """`` k="v" k2`` for the attribute arguments in ``args[:end]``, one allocation.

    Sets ``fallback`` (and returns None) when the list path must run instead:
    more than ``_MAX_PAIRS`` pairs, or a ``@baked`` parameter in a value.
    """
    cdef Pair pairs[_MAX_PAIRS]
    cdef Py_ssize_t count = 0
    cdef Py_ssize_t total = 0
    cdef unsigned int maxchar = 127
    cdef Py_ssize_t i, w
    cdef object arg, arg_type, out
    cdef int status = _PAIR_OK
    cdef bint one_byte
    # Mappings are walked with ``.items()``: Cython then holds a strong
    # reference to each key and value (the validator may run Python code,
    # and another thread may change the dict meanwhile) and takes the dict's
    # lock on each step under free threading. A raw ``PyDict_Next`` loop
    # hands out borrowed pointers that can be freed under us.
    if end == 1:
        # One mapping with one entry ({"href": url}) is the common case.
        arg = <object>PyTuple_GET_ITEM(args, 0)
        if type(arg) is dict and PyDict_Size(arg) == 1:
            for raw_key, raw_value in (<dict>arg).items():
                return _one_pair(raw_key, raw_value, fallback)
    try:
        for i in range(end):
            arg = <object>PyTuple_GET_ITEM(args, i)
            arg_type = type(arg)
            if arg_type is dict:
                for raw_key, raw_value in (<dict>arg).items():
                    status = _push_value(pairs, &count, &total, &maxchar, raw_key, raw_value)
                    if status != _PAIR_OK:
                        break
            elif arg_type is Attrs:
                if PyUnicode_GET_LENGTH((<Attrs>arg).rendered):
                    status = _push(pairs, &count, &total, &maxchar, None, (<Attrs>arg).rendered)
            elif arg is not None:
                for raw_key, raw_value in arg.items():
                    status = _push_value(pairs, &count, &total, &maxchar, raw_key, raw_value)
                    if status != _PAIR_OK:
                        break
            if status != _PAIR_OK:
                fallback[0] = True
                return None
        if count == 0:
            return None
        if count == 1 and pairs[0].key == NULL:
            return <object>pairs[0].value
        out = PyUnicode_New(total, maxchar)
        one_byte = PyUnicode_KIND(out) == PyUnicode_1BYTE_KIND
        w = 0
        for i in range(count):
            if pairs[i].key == NULL:
                _copy_into(out, &w, <object>pairs[i].value, one_byte)
                continue
            _put_char(out, &w, 32, one_byte)
            _copy_into(out, &w, <object>pairs[i].key, one_byte)
            if pairs[i].value != NULL:
                _put_char(out, &w, 61, one_byte)
                _put_char(out, &w, 34, one_byte)
                _copy_into(out, &w, <object>pairs[i].value, one_byte)
                _put_char(out, &w, 34, one_byte)
        return out
    finally:
        for i in range(count):
            Py_XDECREF(pairs[i].key)
            Py_XDECREF(pairs[i].value)


cdef int _add_attr_part(Tag tag, object raw_key, object raw_value, list parts, bint* has_slots) except -1:
    cdef object key
    cdef object fragment
    if type(raw_key) is _BakeSlot:
        raise StarioError(
            "@baked: parameters cannot be used as attribute names",
            context={"tag": tag._repr()},
            help_text=(
                "Parameters may hold attribute values or children, "
                "never attribute names."
            ),
        )
    key = _valid_key(raw_key)
    if type(raw_value) is _BakeSlot:
        PyList_Append(parts, _AttrSlot(key, _slot_name(raw_value)))
        has_slots[0] = True
        return 0
    fragment = _attr_fragment(key, raw_value)
    if fragment is not None:
        PyList_Append(parts, fragment)
    return 0


cdef object _attrs_parts(Tag tag, tuple args, Py_ssize_t end):
    """The list path: a joined str, or a list with ``AttrSlot`` entries at bake time."""
    cdef list parts = []
    cdef bint has_slots = False
    cdef Py_ssize_t i
    cdef object arg
    for i in range(end):
        arg = <object>PyTuple_GET_ITEM(args, i)
        if type(arg) is dict:
            for raw_key, raw_value in (<dict>arg).items():
                _add_attr_part(tag, raw_key, raw_value, parts, &has_slots)
        elif type(arg) is Attrs:
            if PyUnicode_GET_LENGTH((<Attrs>arg).rendered):
                PyList_Append(parts, (<Attrs>arg).rendered)
        elif arg is not None:
            for raw_key, raw_value in arg.items():
                _add_attr_part(tag, raw_key, raw_value, parts, &has_slots)
    if has_slots:
        return parts
    if not parts:
        return None
    return "".join(parts)


cdef inline object _build_attrs(Tag tag, tuple args, Py_ssize_t end):
    cdef bint fallback = False
    cdef object attrs = _attrs_one_string(args, end, &fallback)
    if fallback:
        return _attrs_parts(tag, args, end)
    return attrs


# ---------------------------------------------------------------------------
# Element

cdef class Tag


@cython.final
@cython.freelist(1024)
cdef class Element:
    """One built element. Immutable; only a ``Tag`` call makes one.

    - ``tag``: the ``Tag`` that built it (``el.tag is h.Div``)
    - ``name``: the element name (``"div"``)
    - ``attrs``: the rendered attributes (`` id="x" class="a"``) or None
    - ``children``: a tuple of child nodes (empty when there are none)

    ``el["id"]`` reads one attribute back (``True`` for a bare boolean);
    ``el.with_attrs({...})`` returns a copy with attributes set.
    An element is not a sequence: it does not iterate or index by number.
    """

    cdef readonly Tag tag
    cdef object _attrs        # str, None, or a list of str | AttrSlot at bake time
    cdef tuple _children      # None when empty; the children are _children[_first:]
    cdef Py_ssize_t _first    # > 0 only when _children is the call's own args

    @property
    def name(self):
        return self.tag.name

    @property
    def attrs(self):
        if self._attrs is None or type(self._attrs) is str:
            return self._attrs
        return tuple(self._attrs)

    @property
    def children(self):
        if self._children is None:
            return ()
        if self._first:
            return self._children[self._first:]
        return self._children

    def __getitem__(self, key):
        if type(key) is not str:
            raise TypeError(
                f"Element attributes are read by name, not {type(key).__name__}; "
                "use .children for child nodes"
            )
        cdef object value = _attr_value(self._rendered_attrs(), key)
        if value is None:
            raise KeyError(key)
        return value

    def get(self, str key not None, default=None):
        """One attribute's value (``True`` when bare), else ``default``.

        The value is decoded as a browser reads it (``&amp;`` gives ``&``).
        A name that appears twice gives its first value, as in a browser.
        """
        cdef object value = _attr_value(self._rendered_attrs(), key)
        return default if value is None else value

    def __contains__(self, key):
        return type(key) is str and _attr_value(self._rendered_attrs(), key) is not None

    def __iter__(self):
        raise TypeError("Element is not iterable; use .children for child nodes")

    def __copy__(self):
        return self

    def __deepcopy__(self, memo):
        return self

    def with_attrs(self, *attributes):
        """A copy with these attributes set. A name already present is replaced.

        Accepts the same mappings and ``Attrs`` fragments as a tag call; a
        ``None`` or ``False`` value removes the attribute. A replaced name
        keeps its place, a new name goes last, and every other attribute is
        copied byte for byte. Costs a parse (about 1 us): when the value is
        known at build time, pass it to the tag call instead.
        """
        cdef list names = []
        cdef list fragments = []
        cdef Element e
        cdef object attrs
        for name, start, stop, _ in _parse_attrs(self._rendered_attrs()):
            PyList_Append(names, name)
            PyList_Append(fragments, " " + self._attrs[start:stop])
        for item in attributes:
            if item is None:
                continue
            if type(item) is Attrs:
                for name, start, stop, _ in _parse_attrs((<Attrs>item).rendered):
                    _set_attr(names, fragments, name, " " + (<Attrs>item).rendered[start:stop])
            elif type(item) is dict or (type(item) is not bool and isinstance(item, _Mapping)):
                for raw_key, value in item.items():
                    key = _valid_key(raw_key)
                    _set_attr(names, fragments, key, _attr_fragment(key, value))
            else:
                raise StarioError(
                    f"with_attrs takes mappings and Attrs, not {type(item).__name__}",
                    context={"tag": self.tag._repr(), "value_type": type(item).__name__},
                    help_text="Pass a dict of attributes or an Attrs fragment.",
                    example='link.with_attrs({"class": "active"})',
                )
        attrs = "".join([f for f in fragments if f is not None]) or None
        if attrs is None and self._children is None:
            return self.tag.empty
        e = Element.__new__(Element)
        e.tag = self.tag
        e._attrs = attrs
        e._children = self._children
        e._first = self._first
        return e

    cdef object _rendered_attrs(self):
        if self._attrs is not None and type(self._attrs) is not str:
            raise TypeError("a @baked capture element has no rendered attributes")
        return self._attrs

    def __repr__(self):
        cdef Py_ssize_t count = 0 if self._children is None else PyTuple_GET_SIZE(self._children) - self._first
        return f"<Element {self.tag.name} attrs={self.attrs!r} children={count}>"


def element_parts(Element el not None):
    """``(open, attrs, children, tail)`` for the ``@baked`` flattener.

    Concatenated in order (with ``">"`` after ``attrs`` when there are
    children) they give the element's markup, as the old tuple form did.
    """
    cdef Tag tag = el.tag
    if el._children is None:
        return (tag.tag_start, el._attrs, None, tag.no_children_close)
    if el._attrs is None:
        return (tag.tag_start_no_attrs, None, el.children, tag.closing_tag)
    return (tag.tag_start, el._attrs, el.children, tag.closing_tag)


cdef object _attr_unreadable_error(str attrs, str reason):
    return StarioError(
        f"Cannot read the attributes back: {reason}",
        context={"attrs": attrs[:100]},
        help_text=(
            "An Attrs fragment or SafeString value in this element is not "
            'valid HTML attribute syntax (name, name="v", name=\'v\' or name=v).'
        ),
    )


cdef list _parse_attrs(object attrs):
    """Split a rendered attribute string into ``[(name, start, stop, value)]``.

    ``attrs[start:stop]`` is the attribute's own text, from its name to the
    end of its value. ``value`` is the decoded value, or ``True`` for a bare
    attribute. The syntax is HTML's: whitespace between attributes, optional
    whitespace around ``=``, and a value that is double-quoted,
    single-quoted (``data-signals='{...}'``), or unquoted. Values are
    decoded as a browser decodes them (``&nbsp;`` gives U+00A0).
    """
    cdef list out = []
    cdef str s
    cdef Py_ssize_t i = 0, n, start, name_stop, value_start, value_stop
    cdef Py_UCS4 c, quote
    cdef object value
    if attrs is None:
        return out
    s = attrs
    n = PyUnicode_GET_LENGTH(s)
    while True:
        while i < n and _is_html_space(s[i]):
            i += 1
        if i >= n:
            return out
        start = i
        while i < n and not _is_html_space(s[i]) and s[i] != "=":
            i += 1
        name_stop = i
        if name_stop == start:
            raise _attr_unreadable_error(s, "an attribute has no name")
        while i < n and _is_html_space(s[i]):
            i += 1
        if i >= n or s[i] != "=":
            # A bare attribute; ``i`` already sits on the next name.
            PyList_Append(out, (s[start:name_stop], start, name_stop, True))
            continue
        i += 1
        while i < n and _is_html_space(s[i]):
            i += 1
        if i < n and (s[i] == '"' or s[i] == "'"):
            quote = s[i]
            value_start = i + 1
            value_stop = s.find(quote, value_start)
            if value_stop < 0:
                raise _attr_unreadable_error(s, f"a value has no closing {quote}")
            i = value_stop + 1
        else:
            value_start = i
            while i < n and not _is_html_space(s[i]):
                i += 1
            value_stop = i
        value = s[value_start:value_stop]
        if "&" in value:
            value = _html_unescape(value)
        PyList_Append(out, (s[start:name_stop], start, i, value))


cdef object _attr_value(object attrs, str key):
    """The decoded value of the first attribute named ``key``, else None."""
    for name, _, _, value in _parse_attrs(attrs):
        if name == key:
            return value
    return None


cdef int _set_attr(list names, list fragments, object name, object fragment) except -1:
    """Put ``fragment`` (None: remove) at the first ``name``; drop later copies."""
    cdef Py_ssize_t i
    cdef bint found = False
    for i in range(len(names)):
        if fragments[i] is not None and names[i] == name:
            fragments[i] = None if found else fragment
            found = True
    if not found and fragment is not None:
        PyList_Append(names, name)
        PyList_Append(fragments, fragment)
    return 0


# ---------------------------------------------------------------------------
# Tag

# Tag, VoidTag and their __init__ / __call__ open their docstrings with a
# signature block too: Cython slot methods have no signature otherwise,
# and doc tools (stario.dev's apidoc) read it from there.
cdef class Tag:
    """Tag(name, *, empty='normal', prefix='', raw_text=False)
--

    Callable factory for a single HTML or SVG element name.

    Instantiate with the constructor (e.g. `P = Tag("p")`). Prefer the
    built-in catalogs in `stario.markup.html` and `stario.markup.svg` where they
    exist.

    `empty="normal"` — no children renders `<tag></tag>`; children allowed.
    `empty="void"` — no children renders `<tag/>`; children are an error
    (HTML `br`, `img`, `input`, …). `VoidTag` is the same, typed so that a
    type checker rejects children.
    `empty="self_closing_when_empty"` — no children renders `<tag/>`; children
    allowed when present (SVG leaves like `circle`, `path`, filter primitives).

    `raw_text=True` marks a raw-text element (`script`, `style`): the browser
    does not decode entities inside it, so `str` children go on the wire
    verbatim instead of text-escaped. Text that could end the element early
    (`</script`, `<!--`) is an error.

    Calling the instance (`h.Div(...)`, `h.P("hi")`, etc.) builds an
    `Element`; see `Tag.__call__`.

    Create tags once, at import. On a free-threaded build a tag is
    immortal, so threads building elements from it never write its
    refcount, and it is never freed.
    """

    cdef readonly str name
    cdef readonly str empty_mode
    cdef readonly bint raw_text
    cdef readonly str tag_start            # "<div" (with any prefix)
    cdef readonly str tag_start_no_attrs   # "<div>"
    cdef readonly str closing_tag          # "</div>"
    cdef readonly str no_children_close    # "/>" or "></div>"
    cdef readonly str empty_html           # "<div></div>" or "<br/>"
    cdef readonly Element empty            # the element a bare call returns
    cdef bint _void
    cdef bint _keep_newline                # textarea, pre, listing (see _keep_leading_newline)

    def __init__(
        self,
        str name not None,
        *,
        empty="normal",
        str prefix not None = "",
        bint raw_text=False,
    ):
        """__init__($self, /, name, *, empty='normal', prefix='', raw_text=False)
--

        Create a tag factory.

        `name` is the element name on the wire (e.g. `"div"`, `"circle"`).
        Use `empty="void"` for HTML void elements (children are an error), or
        `empty="self_closing_when_empty"` for SVG-style leaves that self-close
        only when called with no children. Optional `prefix` is prepended to the
        opening tag (e.g. `<!doctype html>` on `HtmlDocument`). `raw_text=True`
        is for `script` and `style`, whose text is not entity-decoded.
        """
        self._setup(name, empty, prefix, raw_text)

    cdef int _setup(self, str name, object empty, str prefix, bint raw_text) except -1:
        """The body of ``__init__``, also called by ``VoidTag.__init__``.

        A C call, so ``self`` keeps the single reference that the
        constructor holds: only a uniquely referenced object is made
        immortal (stario_immortalize). A Python subclass that calls
        ``super().__init__()`` holds more and keeps a mortal tag.
        """
        cdef Element e
        cdef str tag_start, closing_tag, no_children_close
        _bind()
        if self.name is not None:
            raise TypeError("Tag is already initialised; create a new Tag instead")
        if not _TAG_NAME_RE.fullmatch(name):
            raise StarioError(
                f"Invalid tag name: {name!r}",
                context={"tag": name[:100]},
                help_text=(
                    "Tag names must start with an ASCII letter and then contain only "
                    "ASCII letters, digits, or hyphens."
                ),
                example='CustomElement = Tag("my-widget")',
            )
        if empty not in _EMPTY_MODES:
            raise StarioError(
                f"Invalid empty mode for <{name}>: {empty!r}",
                context={"tag": name, "empty": str(empty)},
                help_text=(
                    'Use empty="normal", empty="void", or '
                    'empty="self_closing_when_empty".'
                ),
            )
        self.empty_mode = empty
        self.raw_text = raw_text
        self._void = empty == "void"
        self._keep_newline = name.lower() in ("textarea", "pre", "listing")
        # Every element built from this tag renders these: shared strings
        # (interned, so immortal, on free-threaded builds).
        tag_start = prefix + "<" + name
        closing_tag = f"</{name}>"
        no_children_close = "/>" if empty != "normal" else ">" + closing_tag
        self.tag_start = stario_shared_str(tag_start)
        self.tag_start_no_attrs = stario_shared_str(tag_start + ">")
        self.closing_tag = stario_shared_str(closing_tag)
        self.no_children_close = stario_shared_str(no_children_close)
        self.empty_html = stario_shared_str(tag_start + no_children_close)
        # Immortal while nothing else refers to it yet (validation is done,
        # so a failed call never leaves an immortal object behind).
        stario_immortalize(self)
        e = Element.__new__(Element)
        e.tag = self
        stario_immortalize(e)
        self.empty = e
        self.name = name  # last: marks the tag as ready
        return 0

    def _repr(self):
        return f"Tag(name='{self.name}', empty='{self.empty_mode}')"

    def __repr__(self):
        return self._repr()

    cdef int _raw_walk(self, object child, list run, list out, bint* slots, int depth) except -1:
        """Collect raw-text content in document order.

        ``str`` pieces, numbers and ``@baked`` slots build up one *run*;
        lists are flattened into it. ``None`` and an empty ``SafeString``
        put nothing on the wire, so they never split a run: the text on both
        sides is checked as one. A non-empty ``SafeString`` is the caller's
        own markup: it ends the run and goes out unchecked. An element is an
        error, because its tags would be text inside the raw element.
        """
        cdef object child_type = type(child)
        if child_type is str:
            PyList_Append(run, child)
        elif child_type is list:
            if depth >= _MAX_DEPTH:
                raise StarioError(
                    f"Children of <{self.name}> are nested too deeply",
                    context={"tag": self._repr(), "max_depth": _MAX_DEPTH},
                    help_text="Raw-text children nest lists 1000 levels deep at most; check for a list that contains itself.",
                )
            for item in <list>child:
                self._raw_walk(item, run, out, slots, depth + 1)
        elif child_type is _BakeSlot:
            PyList_Append(run, child)
            slots[0] = True
        elif child is None:
            return 0
        elif child_type is int or child_type is float:
            PyList_Append(run, str(child))
        elif child_type is SafeString:
            if PyUnicode_GET_LENGTH((<SafeString>child).rendered):
                self._raw_flush(run, out, slots)
                PyList_Append(out, child)
        else:
            raise StarioError(
                f"<{self.name}> holds raw text, not elements",
                context={"tag": self._repr(), "child": repr(child)[:100]},
                help_text=(
                    f"The browser reads everything inside <{self.name}> as text, "
                    "so an element there would not be an element. Pass str, or a "
                    "SafeString for markup you control."
                ),
                example='h.Script("console.log(1)")',
            )
        return 0

    cdef int _raw_flush(self, list run, list out, bint* slots) except -1:
        """Close a run: check it once, joined, and emit it as one child.

        The wire concatenates children, so ``"</scr"`` next to ``"ipt>"``
        must fail like ``"</script>"`` does. Without slots the run becomes a
        single ``SafeString``. With slots it becomes a ``RawSlot`` whose
        ``parts`` alternate literal text and slots: adjacent literals are
        joined and checked now, and the splice checks the whole run again
        with the values in place.
        """
        cdef list parts
        cdef list literal
        cdef object text
        if not run:
            return 0
        if not slots[0]:
            text = "".join(run)
            _check_raw_text(text, self.name)
            PyList_Append(out, _safe(text))
        else:
            parts = []
            literal = []
            for item in run:
                if type(item) is str:
                    PyList_Append(literal, item)
                    continue
                if literal:
                    text = "".join(literal)
                    _check_raw_text(text, self.name)
                    PyList_Append(parts, text)
                    del literal[:]
                PyList_Append(parts, item)
            if literal:
                text = "".join(literal)
                _check_raw_text(text, self.name)
                PyList_Append(parts, text)
            PyList_Append(out, _RawSlot(self.name, tuple(parts)))
            slots[0] = False
        del run[:]
        return 0

    cdef tuple _raw_text_children(self, tuple args, Py_ssize_t first):
        cdef list run = []
        cdef list out = []
        cdef bint slots = False
        cdef Py_ssize_t i
        for i in range(first, PyTuple_GET_SIZE(args)):
            self._raw_walk(<object>PyTuple_GET_ITEM(args, i), run, out, &slots, 0)
        self._raw_flush(run, out, &slots)
        return tuple(out)

    cdef object _call_reordered(self, tuple args):
        # Attributes after children are allowed: `h.I("x", {"class": "icon"})`
        # is a natural way to write it, and raising here used to surface
        # only in a server log (often inside a live stream). This slow path
        # runs only for that order; attributes first stays the fast path.
        cdef list attrs = []
        cdef list children = []
        for arg in args:
            if _is_attr_arg(arg):
                PyList_Append(attrs, arg)
            else:
                PyList_Append(children, arg)
        return self(*attrs, *children)

    def __call__(self, *args):
        """__call__($self, /, *children)
--

        Build one element from positional arguments.

        Arguments are processed in order:

        - Each mapping (`dict` or other `Mapping`) or `Attrs` fragment
          renders into the opening tag, in the order given. Mappings are
          not merged or deduplicated: duplicate names render twice. `None`
          values are skipped.
        - Every other argument is a child, in order. Attributes may come
          before or after children: `h.I("x", {"class": "icon"})` renders
          `<i class="icon">x</i>`. Putting them first is the fast path.
        - A child must be `str`, `int`, `float`, `SafeString`, an `Element`,
          a `list` of those, or `None` (skipped). Anything else (a `bool`,
          a `tuple`, an uncalled `Tag`, another object) is an error here,
          at the call that would have put it in the tree.

        Returns an `Element`. A call with no attributes and no children
        returns the tag's cached `empty` element.
        """
        cdef Py_ssize_t n = PyTuple_GET_SIZE(args)
        cdef Py_ssize_t i
        cdef Py_ssize_t first = n
        cdef bint has_children = False
        cdef bint has_attrs = False
        cdef bint has_mapping = False
        cdef bint late_attrs = False
        cdef PyObject* arg
        cdef PyObject* arg_type
        cdef object attrs = None
        cdef tuple children = None
        cdef Element e
        if self.name is None:
            raise TypeError("Tag is not initialised; create it with Tag(name)")
        if n == 0:
            return self.empty

        for i in range(n):
            # Borrowed: ``args`` holds every item for the whole call, and
            # the scan only compares pointers (no refcount writes).
            arg = PyTuple_GET_ITEM(args, i)
            arg_type = stario_type(arg)
            # Child content first: it is what most calls carry. A @baked
            # parameter is child content too while the builder runs.
            if (
                arg_type == <PyObject*>str
                or arg_type == <PyObject*>Element
                or arg_type == <PyObject*>SafeString
                or arg_type == <PyObject*>int
                or arg_type == <PyObject*>float
                or arg_type == <PyObject*>list
                or arg_type == <PyObject*>_BakeSlot
            ):
                pass
            elif arg == <PyObject*>None:
                continue
            elif arg_type == <PyObject*>Attrs:
                if has_children:
                    late_attrs = True
                has_attrs = True
                continue
            elif (
                arg_type == <PyObject*>dict
                or (
                    arg_type != <PyObject*>bool
                    and arg_type != <PyObject*>tuple
                    and isinstance(<object>arg, _Mapping)
                )
            ):
                if has_children:
                    late_attrs = True
                has_attrs = True
                has_mapping = True
                continue
            else:
                raise _bad_child_error(<object>arg, self._repr())
            if not has_children:
                has_children = True
                first = i

        if late_attrs:
            # An attribute after a child: move every attribute in front of
            # the children (each group keeps its order) and build from that.
            return self._call_reordered(args)

        if has_children and self._void:
            raise StarioError(
                f"<{self.name}> is a void element and cannot have children",
                context={"tag": self._repr()},
                help_text=(
                    "Void elements (br, img, input, ...) always render as a single "
                    "self-closing tag. Put the content in a sibling or parent element."
                ),
                example='h.Div(h.Img({"src": "x.png", "alt": "X"}), "caption")',
            )

        if has_attrs:
            attrs = _build_attrs(self, args, first)

        if has_children:
            if self.raw_text:
                children = self._raw_text_children(args, first)
                if not children:
                    children = None
            elif first == 0 or not has_mapping:
                # The args tuple holds only children, None, and immutable
                # Attrs: keep it, and skip the leading attributes.
                children = args
            else:
                # Drop the mappings: they are mutable, and the element must
                # not keep them alive.
                children = args[first:]
                first = 0
            if self._keep_newline:
                children = _keep_leading_newline(children, first)

        if attrs is None and children is None:
            return self.empty

        e = Element.__new__(Element)
        e.tag = self
        e._attrs = attrs
        e._children = children
        if children is not None and not self.raw_text:
            e._first = first
        return e


cdef int _first_leaf_newline(object node, int depth) except -2:
    """Inspect the first non-empty output of ``node``:
    1 if it starts with LF/CR, -1 if it starts with anything else, 0 if empty.
    """
    cdef PyObject* node_type = stario_type(<PyObject*>node)
    cdef object text
    cdef Py_UCS4 c
    cdef int r
    if node is None:
        return 0
    if node_type == <PyObject*>str:
        text = node
    elif node_type == <PyObject*>SafeString:
        text = (<SafeString>node).rendered
    elif node_type == <PyObject*>list:
        if depth >= _MAX_DEPTH:
            return -1
        for item in <list>node:
            r = _first_leaf_newline(item, depth + 1)
            if r != 0:
                return r
        return 0
    else:
        return -1
    if not PyUnicode_GET_LENGTH(text):
        return 0
    c = PyUnicode_READ_CHAR(text, 0)
    return 1 if (c == 10 or c == 13) else -1


cdef tuple _keep_leading_newline(tuple children, Py_ssize_t first):
    """``<textarea>``, ``<pre>``, ``<listing>``: one more newline in front.

    The HTML parser drops one newline right after these start tags, so
    text that starts with a newline would lose it. A child that starts
    with one gets a second; the parser drops that one.
    """
    cdef Py_ssize_t i
    cdef int r
    for i in range(first, PyTuple_GET_SIZE(children)):
        r = _first_leaf_newline(<object>PyTuple_GET_ITEM(children, i), 0)
        if r == 0:
            continue
        if r == 1:
            return children[:i] + ("\n",) + children[i:]
        return children
    return children


@cython.final
cdef class VoidTag(Tag):
    """VoidTag(name, *, prefix='')
--

    A void element factory (`br`, `img`, `input`, ...): attributes only.

    Same as `Tag(name, empty="void")`; the separate type lets a type checker
    reject children (`h.Br("x")`) before the code runs.
    """

    def __init__(self, str name not None, *, str prefix not None = ""):
        """__init__($self, /, name, *, prefix='')
--

        Create a void element factory: ``Tag(name, empty="void", prefix=prefix)``.
        """
        self._setup(name, "void", prefix, False)


stario_disallow_instantiation(Element)


# ---------------------------------------------------------------------------
# classes()

cdef object _class_token_error(object token, str example):
    return StarioError(
        f"Invalid class token type: {type(token).__name__}",
        context={"token_type": type(token).__name__},
        help_text="Class tokens must be strings. Use None or False to omit a token.",
        example=example,
    )


def classes(*tokens):
    """Return a pre-rendered `class` attribute fragment.

    Tokens are `str`, `None` / `False` (skipped), or a mapping of class name
    to a condition: any truthy value includes the name. A call without a
    mapping is cached.
    """
    cdef Py_ssize_t n = PyTuple_GET_SIZE(tokens)
    cdef Py_ssize_t i
    cdef bint cacheable = True
    cdef PyObject* hit
    cdef object token, result, text
    cdef list rendered
    _bind()
    # str, None and False tokens are hashable and fully decide the result,
    # so the token tuple itself is the cache key: `classes("card", None)`
    # hits the cache like `classes("card")` does. A mapping is not cached.
    for i in range(n):
        token = <object>PyTuple_GET_ITEM(tokens, i)
        if type(token) is not str and token is not None and token is not False:
            cacheable = False
            break
    if cacheable and stario_dict_get_ref(_classes_cache, tokens, &hit):
        result = <object>hit
        Py_DECREF(result)
        return result

    rendered = []
    for i in range(n):
        token = <object>PyTuple_GET_ITEM(tokens, i)
        if type(token) is str:
            PyList_Append(rendered, c_escape_attr(token))
        elif token is None or token is False:
            continue
        elif type(token) is dict or (type(token) is not bool and isinstance(token, _Mapping)):
            for name, on in token.items():
                if type(on) is _BakeSlot:
                    raise StarioError(
                        f"@baked: parameters are not supported inside classes() conditional values (class {name!r})",
                        context={"class": name, "parameter": _slot_name(on)},
                        help_text=(
                            "Pass the finished class mapping from outside the baked "
                            "builder, or use a whole classes() fragment as one parameter."
                        ),
                    )
                if on:
                    if type(name) is not str:
                        raise _class_token_error(name, 'h.Div(classes({"btn": is_active}))')
                    PyList_Append(rendered, c_escape_attr(name))
        else:
            raise _class_token_error(token, 'h.Div(classes("btn", "primary"))')

    text = ' class="' + " ".join(rendered) + '"'
    if (
        not cacheable
        or len(_classes_cache) >= _CLASSES_CACHE_MAX
        or PyUnicode_GET_LENGTH(text) > _CLASSES_CACHE_MAX_LEN
    ):
        return _attrs_unchecked(text)
    # Every thread gets the cached fragment, and each element built with it
    # holds its string: on free-threaded builds both are immortal (an
    # interned string; the Attrs is new, so uniquely referenced, until
    # setdefault publishes it). One that loses the insert race is never
    # freed; at most one per racing thread and key.
    result = _attrs_unchecked(stario_shared_str(text))
    stario_immortalize(result)
    return _classes_cache.setdefault(stario_shared_tuple(tokens), result)


# Caches for the Datastar helpers (``stario.datastar``): the same call with
# the same arguments returns the same fragment, as ``classes()`` does. Same
# bound rule as the other caches: a cap on the entries, short texts only,
# never cleared, first insert wins.
FRAGMENT_CACHE_MAX = 4096
cdef Py_ssize_t _FRAGMENT_CACHE_MAX = 4096


def fragment_cache():
    """A new cache dict that every thread reads (immortal on free-threaded builds)."""
    return stario_shared_dict()


def remember_attrs(dict cache not None, tuple key not None, str text not None):
    """``Attrs(text)``, stored in ``cache`` under ``key`` while it has room.

    The stored fragment is immortal on free-threaded builds, so threads
    returning it write no refcount.
    """
    cdef PyObject* hit
    cdef object result
    cdef str clean = _as_str(text, "Attrs")
    if PyUnicode_GET_LENGTH(clean) and not _is_html_space(
        PyUnicode_READ_CHAR(clean, 0)
    ):
        raise StarioError(
            "Attrs fragments must start with a space",
            context={"rendered": clean[:100]},
            help_text=(
                "An Attrs fragment goes straight after the tag name, so it "
                "must be empty or begin with whitespace."
            ),
            example="Attrs(' data-x=\"1\"')",
        )
    if stario_dict_get_ref(cache, key, &hit):
        result = <object>hit
        Py_DECREF(result)
        return result
    if (
        len(cache) >= _FRAGMENT_CACHE_MAX
        or PyUnicode_GET_LENGTH(clean) > _CLASSES_CACHE_MAX_LEN
    ):
        # Full, or a long text (rarely repeated, and it would stay forever):
        # build without storing.
        return _attrs_unchecked(clean)
    result = _attrs_unchecked(stario_shared_str(clean))
    stario_immortalize(result)
    return cache.setdefault(stario_shared_tuple(key), result)


def remember_str(dict cache not None, tuple key not None, str text not None):
    """``text``, stored in ``cache`` under ``key`` while it has room."""
    cdef PyObject* hit
    cdef object result
    cdef str clean = _as_str(text, "remember_str")
    if stario_dict_get_ref(cache, key, &hit):
        result = <object>hit
        Py_DECREF(result)
        return result
    if (
        len(cache) >= _FRAGMENT_CACHE_MAX
        or PyUnicode_GET_LENGTH(clean) > _CLASSES_CACHE_MAX_LEN
    ):
        return clean
    return cache.setdefault(stario_shared_tuple(key), stario_shared_str(clean))


# ``prefix`` -> {key: "prefix-key"}: validated wire names for prefixed().
# Same rules as the other caches: refuse new entries past a cap and never
# clear; insert with setdefault (the first value wins and is never replaced)
# and read with stario_dict_get_ref.
cdef dict _PREFIXED_KEYS = <dict>stario_shared_dict()


cdef object _prefixed_key(object prefix, object key):
    cdef PyObject* hit
    cdef object names = None
    cdef object wire_key
    cdef bint cached = True
    if stario_dict_get_ref(_PREFIXED_KEYS, prefix, &hit):
        names = <object>hit
        Py_DECREF(names)
    elif len(_PREFIXED_KEYS) < 64 and PyUnicode_GET_LENGTH(prefix) <= _CACHE_MAX_LEN:
        names = _PREFIXED_KEYS.setdefault(stario_shared_str(prefix), stario_shared_dict())
    else:
        cached = False
    if cached and type(key) is str and stario_dict_get_ref(names, key, &hit):
        wire_key = <object>hit
        Py_DECREF(wire_key)
        return wire_key
    wire_key = prefix + "-" + _valid_key(key)
    if cached and len(names) < _VALID_KEYS_MAX and PyUnicode_GET_LENGTH(wire_key) <= _CACHE_MAX_LEN:
        wire_key = (<dict>names).setdefault(
            stario_shared_str(key), stario_shared_str(wire_key)
        )
    return wire_key


cdef object _prefixed_fragment(object prefix, object key, object value):
    cdef object wire_key = _prefixed_key(prefix, key)
    cdef object value_type = type(value)
    if value_type is str:
        return _pair_string(wire_key, c_escape_attr(value))
    if value_type is _BakeSlot:
        raise StarioError(
            f"@baked: parameters are not supported inside {prefix}() helper values ('{wire_key}')",
            context={"attribute": wire_key, "parameter": _slot_name(value)},
            help_text=(
                "Pass the flat attribute directly to the baked template instead, "
                f"e.g. h.Div({{{wire_key!r}: value}})."
            ),
        )
    if value_type is int or value_type is float:
        return _pair_string(wire_key, str(value))
    return _attr_fragment(wire_key, value)


cdef Attrs _prefixed(object prefix, object attrs):
    cdef list parts = []
    cdef object fragment
    _bind()
    prefix = _valid_key(prefix)
    if type(attrs) is dict:
        # ``.items()``, not ``PyDict_Next``: see _attrs_one_string.
        for key, value in (<dict>attrs).items():
            fragment = _prefixed_fragment(prefix, key, value)
            if fragment is not None:
                PyList_Append(parts, fragment)
    else:
        for key, value in attrs.items():
            fragment = _prefixed_fragment(prefix, key, value)
            if fragment is not None:
                PyList_Append(parts, fragment)
    if PyList_GET_SIZE(parts) == 1:
        return _attrs_unchecked(<str>PyList_GET_ITEM(parts, 0))
    return _attrs_unchecked("".join(parts))


def prefixed(prefix, attrs):
    """Return pre-rendered `prefix-name` attribute fragments from a flat mapping.

    Import from `stario.markup.attributes`, e.g.
    `from stario.markup.attributes import prefixed`.
    """
    return _prefixed(prefix, attrs)


# ---------------------------------------------------------------------------
# styles()

cdef bint _css_breakout(object s, bint colon) noexcept:
    """True if ``s`` has ``; { } \\ /*`` (and ``:`` when ``colon``): text that
    could end the declaration, open a block, or start a comment."""
    cdef int kind = PyUnicode_KIND(s)
    cdef const void* data = PyUnicode_DATA(s)
    cdef Py_ssize_t i, n = PyUnicode_GET_LENGTH(s)
    cdef Py_UCS4 c
    for i in range(n):
        c = PyUnicode_READ(kind, data, i)
        if (
            c == 59
            or c == 123
            or c == 125
            or c == 92
            or (colon and c == 58)
            or (c == 47 and i + 1 < n and PyUnicode_READ(kind, data, i + 1) == 42)
        ):
            return True
    return False


# ``" ' ( ) / ; [ \\ ] { }`` and LF, FF, CR: the only characters
# _css_value_problem acts on.
cdef unsigned char _CSS_SPECIAL[128]
memset(_CSS_SPECIAL, 0, 128)
for _c in (10, 12, 13, 34, 39, 40, 41, 47, 59, 91, 92, 93, 123, 125):
    _CSS_SPECIAL[_c] = 1


cdef inline bint _is_css_ws(Py_UCS4 c) noexcept:
    return c == 32 or c == 9 or c == 10 or c == 12 or c == 13


cdef inline bint _is_css_ident_char(Py_UCS4 c) noexcept:
    return (
        (65 <= c <= 90)
        or (97 <= c <= 122)
        or (48 <= c <= 57)
        or c == 45  # -
        or c == 95  # _
        or c >= 128
    )


cdef inline bint _is_url_open(int kind, const void* data, Py_ssize_t i) noexcept:
    cdef Py_UCS4 c0, c1, c2
    if i < 3:
        return False
    if i > 3 and _is_css_ident_char(PyUnicode_READ(kind, data, i - 4)):
        return False
    c0 = PyUnicode_READ(kind, data, i - 3)
    c1 = PyUnicode_READ(kind, data, i - 2)
    c2 = PyUnicode_READ(kind, data, i - 1)
    return (
        (c0 == 117 or c0 == 85)
        and (c1 == 114 or c1 == 82)
        and (c2 == 108 or c2 == 76)
    )


cdef int _css_value_problem(object s) noexcept:
    """0 when ``s`` stays inside its declaration, else a code for
    ``css_value_problem``.

    ``; { } \\`` could end the declaration or open a block. An unclosed
    quote, ``(``, ``[`` or ``/*`` is worse: the browser reads the
    declarations that Stario writes after it as part of this value
    (``url(https://x/a`` would take ``;display:none`` into the URL).
    """
    cdef int kind = PyUnicode_KIND(s)
    cdef const void* data = PyUnicode_DATA(s)
    cdef Py_ssize_t i, j, n = PyUnicode_GET_LENGTH(s)
    cdef Py_UCS4 c, next_c, quote = 0
    cdef char stack[64]
    cdef int depth = 0
    cdef bint in_unquoted_url = False
    for i in range(n):
        c = PyUnicode_READ(kind, data, i)
        if c >= 128 or not _CSS_SPECIAL[c]:
            continue  # most of every value: one table read per character
        if c == 59 or c == 123 or c == 125 or c == 92:  # ; { } \
            return 1
        if quote:
            if c == quote:
                quote = 0
            elif c == 10 or c == 12 or c == 13:
                return 8  # CSS ends the string at a line break
        elif in_unquoted_url:
            if c == 41:  # )
                depth -= 1
                in_unquoted_url = False
            elif c == 34 or c == 39 or c == 40:  # " ' (
                return 10
            elif c == 47 and i + 1 < n and PyUnicode_READ(kind, data, i + 1) == 42:  # /*
                return 7
        elif c == 34 or c == 39:  # " '
            quote = c
        elif c == 40:  # (
            if depth >= 64:
                return 9
            if _is_url_open(kind, data, i):
                j = i + 1
                while j < n and _is_css_ws(PyUnicode_READ(kind, data, j)):
                    j += 1
                if j < n:
                    next_c = PyUnicode_READ(kind, data, j)
                    if next_c == 34 or next_c == 39:
                        stack[depth] = 40
                    else:
                        stack[depth] = 117  # 'u': unquoted url(...)
                        in_unquoted_url = True
                else:
                    stack[depth] = 117
                    in_unquoted_url = True
            else:
                stack[depth] = 40
            depth += 1
        elif c == 41:  # )
            if depth == 0 or stack[depth - 1] != 40:
                return 4
            depth -= 1
        elif c == 91:  # [
            if depth >= 64:
                return 9
            stack[depth] = 91
            depth += 1
        elif c == 93:  # ]
            if depth == 0 or stack[depth - 1] != 91:
                return 6
            depth -= 1
        elif c == 47 and i + 1 < n and PyUnicode_READ(kind, data, i + 1) == 42:  # /*
            return 7
    if quote:
        return 2
    if depth:
        return 5 if stack[depth - 1] == 91 else 3
    return 0


def css_value_problem(str value not None):
    """Why a ``styles()`` value could leave its declaration, or None.

    Internal: the error messages in ``stario.markup.attributes``.
    """
    cdef int code = _css_value_problem(value)
    if code == 0:
        return None
    return (
        None,
        "has ';', '{', '}' or '\\', which could start another declaration",
        "has an unclosed quote",
        "has an unclosed '('",
        "has a ')' with no matching '('",
        "has an unclosed '['",
        "has a ']' with no matching '['",
        "has '/*', which starts a comment",
        "has a line break inside a quote, which ends the string there",
        "nests '(' or '[' too deeply",
        "has a quote or '(' inside an unquoted url(...)",
    )[code]


cdef object _call_styles_checked(object declarations):
    cdef object out = _styles_checked(declarations)
    cdef object key, value
    for key, value in declarations.items():
        if value is None or value is False:
            continue
        if isinstance(key, str) and "/*" in key:
            raise StarioError(
                f"Invalid CSS property name: {key!r}",
                context={"property": key},
                help_text=(
                    "CSS property names must not contain ':', ';', '{', '}', "
                    "'\\', or '/*' characters."
                ),
                example='h.Div(styles({"background-color": "red"}))',
            )
    return out


def styles(declarations):
    """Return a pre-rendered `style` attribute fragment."""
    cdef list parts = []
    cdef object value_type, key_type, rendered_value
    # Only the plain case runs here: str keys and str / int / float values
    # that need no error. Anything else goes to the Python version in
    # stario.markup.attributes, which owns the checks and their messages
    # (and raises the same error it always did).
    for key, value in declarations.items():
        if value is None or value is False:
            continue
        key_type = type(key)
        value_type = type(value)
        if (
            key_type is not str
            or PyUnicode_GET_LENGTH(key) == 0
            or PyUnicode_READ_CHAR(key, 0) == 64  # "@"
            or _css_breakout(key, True)
        ):
            return _call_styles_checked(declarations)
        if value_type is str:
            # Check the value itself: its escaped form has `;` in every
            # entity (`&quot;`), which is not a breakout.
            if _css_value_problem(value):
                return _call_styles_checked(declarations)
            rendered_value = c_escape_attr(value)
        elif value_type is int or value_type is float:
            rendered_value = str(value)
        else:
            return _call_styles_checked(declarations)
        PyList_Append(parts, f"{c_escape_attr(key)}:{rendered_value};")
    return _attrs_unchecked(f' style="{"".join(parts)}"')


cdef object _styles_checked(object declarations):
    global _styles_checked_fn, _styles_bound
    if not stario_flag_get(&_styles_bound):
        with _bind_lock:
            if not stario_flag_get(&_styles_bound):
                from stario.markup.attributes import _styles_checked as checked

                _styles_checked_fn = checked
                stario_flag_set(&_styles_bound, 1)
    return _styles_checked_fn(declarations)


# ---------------------------------------------------------------------------
# Render: depth-first into one UTF-8 buffer

cdef struct Buf:
    char* data
    Py_ssize_t len
    Py_ssize_t cap
    bint heap
    bint ascii      # every byte written so far is below 0x80


cdef int _grow(Buf* b, Py_ssize_t need) except -1:
    cdef Py_ssize_t target
    cdef Py_ssize_t cap
    cdef char* p
    if need < 0 or need > PY_SSIZE_T_MAX - b.len:
        raise MemoryError()
    target = b.len + need
    cap = b.cap
    while cap < target:
        if cap > PY_SSIZE_T_MAX // 2:
            cap = target
            break
        cap *= 2
    if b.heap:
        p = <char*>PyMem_Realloc(b.data, cap)
    else:
        p = <char*>PyMem_Malloc(cap)
        if p != NULL:
            memcpy(p, b.data, b.len)
    if p == NULL:
        raise MemoryError()
    b.data = p
    b.cap = cap
    b.heap = True
    return 0


cdef inline int _write(Buf* b, const char* s, Py_ssize_t n) except -1:
    cdef Py_ssize_t i
    cdef char* d
    if n > b.cap - b.len:
        _grow(b, n)
    d = b.data + b.len
    if n <= 16:
        # Tag names and short text: a loop the compiler keeps inline,
        # cheaper than a memcpy call for a few bytes.
        for i in range(n):
            d[i] = s[i]
    else:
        memcpy(d, s, n)
    b.len += n
    return 0


cdef int _write_escaped(Buf* b, const unsigned char* p, Py_ssize_t n) except -1:
    """Copy UTF-8 (or ASCII) bytes, escaping ``& < >``.

    The clean prefix is found eight bytes at a time; for most text that is
    all of it, and it goes out in one copy. Otherwise the copy runs in chunks
    of ``_TEXT_CHUNK`` bytes with one worst-case reserve per chunk.
    """
    cdef Py_ssize_t k, start, stop, w
    cdef unsigned char c
    cdef char* d
    start = stario_clean_run(p, n)
    if start == n:
        return _write(b, <const char*>p, n)
    if start < 32:
        start = 0
    else:
        _write(b, <const char*>p, start)
    while start < n:
        stop = n if n - start <= _TEXT_CHUNK else start + _TEXT_CHUNK
        if (stop - start) * 5 > b.cap - b.len:
            _grow(b, (stop - start) * 5)
        d = b.data + b.len
        w = 0
        for k in range(start, stop):
            c = p[k]
            if not stario_text_escape[c]:
                d[w] = <char>c
                w += 1
            elif c == 38:
                d[w] = 38; d[w + 1] = 97; d[w + 2] = 109; d[w + 3] = 112; d[w + 4] = 59
                w += 5
            elif c == 60:
                d[w] = 38; d[w + 1] = 108; d[w + 2] = 116; d[w + 3] = 59
                w += 4
            else:
                d[w] = 38; d[w + 1] = 103; d[w + 2] = 116; d[w + 3] = 59
                w += 4
        b.len += w
        start = stop
    return 0


cdef int _write_utf8(Buf* b, object s, bint escape) except -1:
    """``s`` (not ASCII) as UTF-8, escaping ``& < >`` when ``escape``.

    Encoded straight into the buffer, rather than through
    ``PyUnicode_AsUTF8AndSize``, which allocates a UTF-8 copy and keeps it
    on the str: a fresh string per request pays for both. The
    encode works in chunks of ``_TEXT_CHUNK`` characters that each reserve
    their worst case (5 bytes a character when escaping, else ``kind + 1``).
    A surrogate, which UTF-8 cannot encode, goes back to
    ``PyUnicode_AsUTF8AndSize`` so that CPython raises its usual
    ``UnicodeEncodeError``.
    """
    cdef int kind
    cdef const char* data
    cdef Py_ssize_t n, start = 0, stop, w, per
    b.ascii = False
    kind = PyUnicode_KIND(s)
    data = <const char*>PyUnicode_DATA(s)
    n = PyUnicode_GET_LENGTH(s)
    per = 5 if escape else kind + 1
    while start < n:
        stop = n if n - start <= _TEXT_CHUNK else start + _TEXT_CHUNK
        if (stop - start) * per > b.cap - b.len:
            _grow(b, (stop - start) * per)
        w = stario_utf8_into(b.data + b.len, kind, data + start * kind, stop - start, escape)
        if w < 0:
            PyUnicode_AsUTF8AndSize(s, &w)  # raises for the surrogate
            raise UnicodeEncodeError("utf-8", s, start, stop, "surrogates not allowed")
        b.len += w
        start = stop
    return 0


cdef inline int _write_str(Buf* b, object s) except -1:
    """Copy trusted markup (tag pieces, attributes, ``SafeString``) as UTF-8.

    These strings are mostly long-lived, so text that is not ASCII goes
    through ``PyUnicode_AsUTF8AndSize``: CPython keeps the UTF-8 on the str
    and the next render copies it.
    """
    cdef Py_ssize_t n
    cdef const char* p
    if PyUnicode_IS_ASCII(s):
        return _write(b, <const char*>PyUnicode_DATA(s), PyUnicode_GET_LENGTH(s))
    b.ascii = False
    p = PyUnicode_AsUTF8AndSize(s, &n)
    return _write(b, p, n)


cdef inline int _write_text(Buf* b, object s) except -1:
    """Copy ``s`` as UTF-8 and escape ``& < >`` on the way."""
    if PyUnicode_IS_ASCII(s):
        return _write_escaped(
            b, <const unsigned char*>PyUnicode_DATA(s), PyUnicode_GET_LENGTH(s)
        )
    return _write_utf8(b, s, True)


cdef inline int _write_str_ptr(Buf* b, PyObject* s) except -1:
    return _write_str(b, <object>s)


cdef int _render_element(Element e, Buf* b, int depth) except -1:
    # Borrowed reads, no references taken: an element never changes after
    # it is built, and the caller holds it (so its tag, attributes and
    # children stay alive) for the whole walk. A reference would write the
    # refcount of every object in a subtree that all threads render, such
    # as a module-level element, from every thread.
    cdef PyObject* tag = <PyObject*>e.tag
    cdef PyObject* attrs = <PyObject*>e._attrs
    cdef PyObject* children = <PyObject*>e._children
    cdef PyObject* child
    cdef PyObject* child_type
    cdef Py_ssize_t i
    if attrs == <PyObject*>None:
        if children == <PyObject*>None:
            return _write_str_ptr(b, <PyObject*>(<Tag>tag).empty_html)
        _write_str_ptr(b, <PyObject*>(<Tag>tag).tag_start_no_attrs)
    else:
        if type(<object>attrs) is not str:
            for part in <object>attrs:
                if type(part) is _AttrSlot:
                    raise _unfilled_attr_slot_error(part)
            raise StarioError("Invalid attribute parts in render tree")
        _write_str_ptr(b, <PyObject*>(<Tag>tag).tag_start)
        _write_str_ptr(b, attrs)
        if children == <PyObject*>None:
            return _write_str_ptr(b, <PyObject*>(<Tag>tag).no_children_close)
        _write(b, ">", 1)
    if depth >= _MAX_DEPTH:
        raise RecursionError("HTML tree is nested too deeply")
    for i in range(e._first, PyTuple_GET_SIZE(<object>children)):
        # Text and elements, the usual children, without the _render_node
        # call (the tuple holds each child; type compared, not referenced).
        child = PyTuple_GET_ITEM(<object>children, i)
        child_type = stario_type(child)
        if child_type == <PyObject*>str:
            _write_text(b, <object>child)
        elif child_type == <PyObject*>Element:
            _render_element(<Element>child, b, depth + 1)
        else:
            _render_node(<object>child, b, depth + 1)
    return _write_str_ptr(b, <PyObject*>(<Tag>tag).closing_tag)


cdef int _render_node(object node, Buf* b, int depth) except -1:
    cdef PyObject* node_type = stario_type(<PyObject*>node)
    if node_type == <PyObject*>str:
        return _write_text(b, node)
    if node_type == <PyObject*>Element:
        return _render_element(<Element>node, b, depth)
    if node_type == <PyObject*>SafeString:
        # Immutable, and held by the caller: a borrowed read (see above).
        return _write_str_ptr(b, <PyObject*>(<SafeString>node).rendered)
    if node_type == <PyObject*>list:
        if depth >= _MAX_DEPTH:
            raise RecursionError("HTML tree is nested too deeply")
        # Cython's list loop reads the length on each step and takes a
        # strong reference to each item: another thread may change the list.
        for item in <list>node:
            _render_node(item, b, depth + 1)
        return 0
    if node_type == <PyObject*>int or node_type == <PyObject*>float:
        return _write_str(b, str(node))
    if node is None:
        return 0
    raise _bad_node_error(node)


cdef int _render_into(object nodes, Buf* b) except -1:
    if type(nodes) is tuple:
        for i in range(PyTuple_GET_SIZE(nodes)):
            _render_node(<object>PyTuple_GET_ITEM(nodes, i), b, 0)
    else:
        for node in nodes:
            _render_node(node, b, 0)
    return 0


cdef object _render_error(BaseException e, object root_count):
    if isinstance(e, UnicodeEncodeError):
        return StarioError(
            "Text contains a lone surrogate, which UTF-8 cannot encode",
            context={
                "character": f"U+{ord((<object>e).object[(<object>e).start]):04X}",
                "text": (<object>e).object[:100],
            },
            help_text=(
                "A lone surrogate (U+D800 to U+DFFF) usually comes from broken "
                "input, such as a JSON string with a lone \\ud800 escape. Clean "
                "the text before rendering it."
            ),
            example="text.encode('utf-8', 'replace').decode('utf-8')",
        )
    if isinstance(e, RecursionError):
        return StarioError(
            "HTML tree is nested too deeply to render",
            context={"root_count": root_count if root_count is not None else "unknown"},
            help_text=(
                "The renderer walks elements recursively and stops at "
                "1000 levels of nesting. Real markup never nests this deep; "
                "check for a cycle or a self-referencing node."
            ),
        )
    return StarioError(
        f"Unexpected error while rendering HTML: {type(e).__name__}: {e}",
        context={
            "error_type": type(e).__name__,
            "error_message": str(e),
            "node_count": root_count if root_count is not None else "unknown",
        },
        help_text="Check that all HTML elements are valid types and properly structured.",
        example='render(h.Div({"class": "container"}, h.P("Hello")))',
    )


cdef bint _has_surrogate(object s) noexcept:
    cdef int kind = PyUnicode_KIND(s)
    cdef Py_ssize_t n = PyUnicode_GET_LENGTH(s)
    cdef Py_ssize_t i
    cdef const Py_UCS2* p2
    cdef const Py_UCS4* p4
    cdef Py_UCS4 ch
    if kind == PyUnicode_1BYTE_KIND:
        return False
    if kind == PyUnicode_2BYTE_KIND:
        p2 = <const Py_UCS2*>PyUnicode_DATA(s)
        for i in range(n):
            if 0xD800 <= p2[i] <= 0xDFFF:
                return True
        return False
    p4 = <const Py_UCS4*>PyUnicode_DATA(s)
    for i in range(n):
        ch = p4[i]
        if 0xD800 <= ch <= 0xDFFF:
            return True
    return False


cdef object _render(object nodes, object root_count, bint as_bytes):
    cdef char stack[_STACK_BUF]
    cdef Buf b
    cdef object out
    b.data = stack
    b.len = 0
    b.cap = _STACK_BUF
    b.heap = False
    b.ascii = True
    _bind()
    try:
        if (
            type(nodes) is tuple
            and PyTuple_GET_SIZE(nodes) == 1
            and type(<object>PyTuple_GET_ITEM(nodes, 0)) is SafeString
        ):
            # One trusted fragment (a @baked result): its text is the
            # markup. ASCII needs no buffer; other text is encoded once.
            out = (<SafeString>PyTuple_GET_ITEM(nodes, 0)).rendered
            if as_bytes:
                if PyUnicode_IS_ASCII(out):
                    return PyBytes_FromStringAndSize(
                        <const char*>PyUnicode_DATA(out), PyUnicode_GET_LENGTH(out)
                    )
                return PyUnicode_AsUTF8String(out)
            if PyUnicode_IS_ASCII(out):
                return out
            if PyUnicode_KIND(out) == PyUnicode_1BYTE_KIND or not _has_surrogate(out):
                return out
            # Lone surrogate: encode so Python raises UnicodeEncodeError -> StarioError.
            PyUnicode_AsUTF8String(out)
        _render_into(nodes, &b)
        if as_bytes:
            return PyBytes_FromStringAndSize(b.data, b.len)
        if b.ascii:
            # A copy: no UTF-8 decode (and its validation) for ASCII markup.
            out = PyUnicode_New(b.len, 127)
            memcpy(PyUnicode_DATA(out), b.data, b.len)
            return out
        return PyUnicode_DecodeUTF8(b.data, b.len, NULL)
    except StarioError:
        raise
    except Exception as e:
        raise _render_error(e, root_count) from e
    finally:
        if b.heap:
            PyMem_Free(b.data)


def render(*nodes):
    """Walk HTML fragments depth-first and return one string.

    Accepts any number of root nodes (variadic). Plain `str` in child position
    is HTML text-escaped; attribute escaping happens inside `Tag` when the
    opening tag is built. `SafeString` is emitted unchanged (trusted).

    Fragments from `baked` are `SafeString` values. Pass them as one root, e.g.
    `render(layout(a, b))`. You can also nest `layout(...)` wherever an element
    child is accepted, same as `h.Div(...)`.
    """
    return _render(nodes, PyTuple_GET_SIZE(nodes), False)


def render_bytes(*nodes):
    """`render`, encoded: the UTF-8 bytes of the markup, with no str in between.

    `w.html()` and the Datastar element patch use this.
    """
    return _render(nodes, PyTuple_GET_SIZE(nodes), True)


def splice_child(value):
    """One ``@baked`` child slot: the same value ladder as `render`."""
    cdef object value_type = type(value)
    if value_type is str:
        return c_escape_text(value)
    if value is None:
        return ""
    if value_type is SafeString:
        return (<SafeString>value).rendered
    if value_type is int or value_type is float:
        return str(value)
    return _render((value,), 1, False)


# Make module-level Cython functions immortal (free-threaded builds).
if STARIO_FREE_THREADED:
    for _v in list(globals().values()):
        if type(_v) is type(render) and getattr(_v, "__module__", None) == __name__:
            stario_immortalize_owned(_v)
    del _v
