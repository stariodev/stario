# cython: language_level=3, boundscheck=False, wraparound=False, cdivision=True, auto_pickle=False, freethreading_compatible=True
"""Brotli and zstd, using the same C codecs as the HTTP writer; xxHash64 for
asset fingerprints."""

cimport cython
from cpython.bytes cimport PyBytes_AS_STRING, PyBytes_FromStringAndSize, PyBytes_GET_SIZE
from cpython.pycapsule cimport PyCapsule_New
from cpython.ref cimport PyObject
from libc.stdint cimport uint64_t
from cpython.buffer cimport PyBUF_FORMAT, PyBUF_ND, PyBuffer_Release, PyObject_GetBuffer
from libc.string cimport memcpy, memset

cdef extern from "stario_immortal.h":
    int STARIO_FREE_THREADED
    int stario_immortalize_owned(PyObject* op) noexcept

cdef extern from "Python.h":
    ctypedef struct PyMutex:
        pass
    void PyMutex_Lock(PyMutex* m) noexcept nogil
    void PyMutex_Unlock(PyMutex* m) noexcept nogil

from stario.exceptions import StarioError, StarioRuntime

from stario_cython.compression_buf cimport (
    STARIO_CODECS_CAPSULE_NAME,
    StarioBrotli,
    StarioBrotliDecoder,
    StarioZstd,
    StarioZstdDecoder,
    stario_brotli_acquire,
    stario_brotli_block_borrowed,
    stario_brotli_compress_borrowed,
    stario_brotli_decoder_finished,
    stario_brotli_decoder_free,
    stario_brotli_decoder_new,
    stario_brotli_decoder_push_borrowed,
    stario_brotli_decoder_push_bounded,
    stario_brotli_decoder_version,
    stario_brotli_decompress_borrowed,
    stario_brotli_finish_borrowed,
    stario_brotli_release,
    stario_codecs_api,
    stario_zstd_acquire,
    stario_zstd_block_borrowed,
    stario_zstd_decoder_finished,
    stario_zstd_decoder_free,
    stario_zstd_decoder_new,
    stario_zstd_decoder_push_borrowed,
    stario_zstd_decoder_push_bounded,
    stario_zstd_decompress_borrowed,
    stario_zstd_finish_borrowed,
    stario_zstd_release,
)

# C function-pointer table consumed by `stario_cython.exchange` so
# `compression_buf.c` and its thread-local encoder pools exist once per process.
_C_API = PyCapsule_New(<void*>stario_codecs_api(), STARIO_CODECS_CAPSULE_NAME, NULL)


cdef object _owned_bytes(const unsigned char* data, size_t n):
    # ``*_borrowed`` out-pointers live in the codec's scratch buffer, valid
    # only until its next call — copy into owned bytes before returning.
    if n == 0:
        return b""
    return PyBytes_FromStringAndSize(<const char*>data, <Py_ssize_t>n)


cdef inline const unsigned char* _bytes_ptr(bytes data, size_t* n) noexcept:
    n[0] = <size_t>PyBytes_GET_SIZE(data)
    if n[0] == 0:
        return NULL
    return <const unsigned char*>PyBytes_AS_STRING(data)


def brotli_compress(bytes data not None, int level=4, int window=0) -> bytes:
    """Whole buffer in one call (no stream encoder)."""
    cdef const unsigned char* out = NULL
    cdef size_t out_len = 0
    cdef const unsigned char* ptr
    cdef size_t n
    cdef int rc
    ptr = _bytes_ptr(data, &n)
    if n >= 4096:
        with nogil:
            rc = stario_brotli_compress_borrowed(level, window, ptr, n, &out, &out_len)
    else:
        rc = stario_brotli_compress_borrowed(level, window, ptr, n, &out, &out_len)
    if rc != 0:
        raise StarioError("brotli compression failed")
    return _owned_bytes(out, out_len)


def brotli_decoder_version() -> tuple:
    """Linked ``libbrotlidec`` as ``(major, minor, patch)``.

    Packed with ``BROTLI_MAKE_HEX_VERSION`` (minor and patch are 12 bits).
    """
    cdef unsigned int packed = stario_brotli_decoder_version()
    return (
        int(packed >> 24),
        int((packed >> 12) & 0xFFF),
        int(packed & 0xFFF),
    )


def brotli_decompress(bytes data not None) -> bytes:
    cdef const unsigned char* out = NULL
    cdef size_t out_len = 0
    cdef const unsigned char* ptr
    cdef size_t n
    cdef int rc
    ptr = _bytes_ptr(data, &n)
    if n >= 4096:
        with nogil:
            rc = stario_brotli_decompress_borrowed(ptr, n, &out, &out_len)
    else:
        rc = stario_brotli_decompress_borrowed(ptr, n, &out, &out_len)
    if rc != 0:
        raise StarioError("brotli decompression failed")
    return _owned_bytes(out, out_len)


def zstd_compress(bytes data not None, int level=3, int window=0) -> bytes:
    cdef StarioZstd* enc = stario_zstd_acquire(level, window, 0, 0)
    cdef const unsigned char* out = NULL
    cdef size_t out_len = 0
    cdef const unsigned char* ptr
    cdef size_t n
    cdef int rc
    if enc == NULL:
        raise StarioError("zstd stream init failed")
    try:
        ptr = _bytes_ptr(data, &n)
        if n >= 4096:
            with nogil:
                rc = stario_zstd_finish_borrowed(enc, ptr, n, &out, &out_len)
        else:
            rc = stario_zstd_finish_borrowed(enc, ptr, n, &out, &out_len)
        if rc != 0:
            raise StarioError("zstd compression failed")
        return _owned_bytes(out, out_len)
    finally:
        stario_zstd_release(enc)


def zstd_decompress(bytes data not None) -> bytes:
    cdef const unsigned char* out = NULL
    cdef size_t out_len = 0
    cdef const unsigned char* ptr
    cdef size_t n
    cdef int rc
    ptr = _bytes_ptr(data, &n)
    if n >= 4096:
        with nogil:
            rc = stario_zstd_decompress_borrowed(ptr, n, &out, &out_len)
    else:
        rc = stario_zstd_decompress_borrowed(ptr, n, &out, &out_len)
    if rc != 0:
        raise StarioError("zstd decompression failed")
    return _owned_bytes(out, out_len)


# The stream classes hold one C codec state each. On a free-threaded build two
# threads calling one object at once would race on that state (and a double
# finish() would put one encoder in the pool twice), so every method runs
# in a critical section on the object; with the GIL it costs nothing.


@cython.final
@cython.no_gc
cdef class BrotliEncoder:
    cdef StarioBrotli* _enc

    def __cinit__(self, int level, int window=0):
        self._enc = stario_brotli_acquire(level, window, 0)
        if self._enc == NULL:
            raise StarioError("brotli stream init failed")

    def __dealloc__(self):
        if self._enc != NULL:
            stario_brotli_release(self._enc)
            self._enc = NULL

    def block(self, bytes data not None) -> bytes:
        cdef const unsigned char* out = NULL
        cdef size_t out_len = 0
        cdef const unsigned char* ptr
        cdef size_t n
        with cython.critical_section(self):
            if self._enc == NULL:
                raise StarioRuntime("brotli encoder is finished")
            ptr = _bytes_ptr(data, &n)
            if stario_brotli_block_borrowed(self._enc, ptr, n, &out, &out_len) != 0:
                raise StarioError("brotli stream failed")
            return _owned_bytes(out, out_len)

    def finish(self, bytes data not None = b"") -> bytes:
        cdef const unsigned char* out = NULL
        cdef size_t out_len = 0
        cdef const unsigned char* ptr
        cdef size_t n
        with cython.critical_section(self):
            if self._enc == NULL:
                return b""
            try:
                ptr = _bytes_ptr(data, &n)
                if stario_brotli_finish_borrowed(self._enc, ptr, n, &out, &out_len) != 0:
                    raise StarioError("brotli finish failed")
                return _owned_bytes(out, out_len)
            finally:
                stario_brotli_release(self._enc)
                self._enc = NULL


@cython.final
@cython.no_gc
cdef class ZstdEncoder:
    cdef StarioZstd* _enc

    def __cinit__(self, int level, int window=0):
        self._enc = stario_zstd_acquire(level, window, 0, 0)
        if self._enc == NULL:
            raise StarioError("zstd stream init failed")

    def __dealloc__(self):
        if self._enc != NULL:
            stario_zstd_release(self._enc)
            self._enc = NULL

    def block(self, bytes data not None) -> bytes:
        cdef const unsigned char* out = NULL
        cdef size_t out_len = 0
        cdef const unsigned char* ptr
        cdef size_t n
        with cython.critical_section(self):
            if self._enc == NULL:
                raise StarioRuntime("zstd encoder is finished")
            ptr = _bytes_ptr(data, &n)
            if stario_zstd_block_borrowed(self._enc, ptr, n, &out, &out_len) != 0:
                raise StarioError("zstd stream failed")
            return _owned_bytes(out, out_len)

    def finish(self, bytes data not None = b"") -> bytes:
        cdef const unsigned char* out = NULL
        cdef size_t out_len = 0
        cdef const unsigned char* ptr
        cdef size_t n
        with cython.critical_section(self):
            if self._enc == NULL:
                return b""
            try:
                ptr = _bytes_ptr(data, &n)
                if stario_zstd_finish_borrowed(self._enc, ptr, n, &out, &out_len) != 0:
                    raise StarioError("zstd finish failed")
                return _owned_bytes(out, out_len)
            finally:
                stario_zstd_release(self._enc)
                self._enc = NULL


@cython.final
@cython.no_gc
cdef class BrotliDecoder:
    """Streaming decoder. ``decompress(data, max_length)`` returns at most
    ``max_length`` bytes (0: no bound) and keeps the input it did not take in
    ``unconsumed_tail``, like ``zlib.decompressobj``. Call again with that
    tail (or ``b""`` to drain held output) while the output came back full."""

    cdef StarioBrotliDecoder* _dec
    cdef readonly bytes unconsumed_tail

    def __cinit__(self):
        self.unconsumed_tail = b""
        self._dec = stario_brotli_decoder_new()
        if self._dec == NULL:
            raise StarioError("brotli decoder init failed")

    def __dealloc__(self):
        if self._dec != NULL:
            stario_brotli_decoder_free(self._dec)
            self._dec = NULL

    def decompress(self, bytes data not None, Py_ssize_t max_length=0) -> bytes:
        cdef const unsigned char* out = NULL
        cdef size_t out_len = 0
        cdef size_t consumed = 0
        cdef const unsigned char* ptr
        cdef size_t n
        if max_length < 0:
            raise ValueError("max_length must be 0 (no bound) or positive")
        with cython.critical_section(self):
            ptr = _bytes_ptr(data, &n)
            if max_length == 0:
                if stario_brotli_decoder_push_borrowed(self._dec, ptr, n, &out, &out_len) != 0:
                    raise StarioError("brotli decompression failed")
                self.unconsumed_tail = b""
                return _owned_bytes(out, out_len)
            if stario_brotli_decoder_push_bounded(
                self._dec, ptr, n, <size_t>max_length, &consumed, &out, &out_len
            ) != 0:
                raise StarioError("brotli decompression failed")
            self.unconsumed_tail = data[consumed:] if consumed < n else b""
            return _owned_bytes(out, out_len)

    def is_finished(self) -> bool:
        with cython.critical_section(self):
            return stario_brotli_decoder_finished(self._dec) != 0


@cython.final
@cython.no_gc
cdef class ZstdDecoder:
    """Streaming decoder. ``decompress(data, max_length)`` returns at most
    ``max_length`` bytes (0: no bound) and keeps the input it did not take in
    ``unconsumed_tail``, like ``zlib.decompressobj``. Call again with that
    tail (or ``b""`` to drain held output) while the output came back full.

    ``window_log_max``: the largest window a frame may ask for, as a power of
    two (0: libzstd's limit, 2^27). HTTP's ``zstd`` coding allows 2^23, 8 MiB
    (RFC 9659); the client passes 23. A frame over it raises ``StarioError``
    at its header, before the window is allocated."""

    cdef StarioZstdDecoder* _dec
    cdef readonly bytes unconsumed_tail
    cdef int _window_log_max

    def __cinit__(self, int window_log_max=0):
        if window_log_max != 0 and not (10 <= window_log_max <= 31):
            raise ValueError("window_log_max must be 0 or between 10 and 31")
        self.unconsumed_tail = b""
        self._window_log_max = window_log_max
        self._dec = stario_zstd_decoder_new(window_log_max)
        if self._dec == NULL:
            raise StarioError("zstd decoder init failed")

    cdef object _failure(self, int code):
        if code == -2:
            if self._window_log_max > 0:
                return StarioError(
                    "zstd frame window is larger than "
                    f"{(<uint64_t>1) << self._window_log_max} bytes "
                    f"(window_log_max {self._window_log_max})"
                )
            return StarioError("zstd frame window exceeds decoder limit")
        return StarioError("zstd decompression failed")

    def __dealloc__(self):
        if self._dec != NULL:
            stario_zstd_decoder_free(self._dec)
            self._dec = NULL

    def decompress(self, bytes data not None, Py_ssize_t max_length=0) -> bytes:
        cdef const unsigned char* out = NULL
        cdef size_t out_len = 0
        cdef size_t consumed = 0
        cdef const unsigned char* ptr
        cdef size_t n
        cdef int code
        if max_length < 0:
            raise ValueError("max_length must be 0 (no bound) or positive")
        with cython.critical_section(self):
            ptr = _bytes_ptr(data, &n)
            if max_length == 0:
                code = stario_zstd_decoder_push_borrowed(self._dec, ptr, n, &out, &out_len)
                if code != 0:
                    raise self._failure(code)
                self.unconsumed_tail = b""
                return _owned_bytes(out, out_len)
            code = stario_zstd_decoder_push_bounded(
                self._dec, ptr, n, <size_t>max_length, &consumed, &out, &out_len
            )
            if code != 0:
                raise self._failure(code)
            self.unconsumed_tail = data[consumed:] if consumed < n else b""
            return _owned_bytes(out, out_len)

    def is_finished(self) -> bool:
        with cython.critical_section(self):
            return stario_zstd_decoder_finished(self._dec) != 0


# -- xxHash64 (seed 0) for asset fingerprints ------------------------------------
#
# Matches the ``xxhash`` package API. ``stario.filesystem`` hashes every
# asset with it; the digests must never change (they are in cached URLs).

cdef extern from *:
    uint64_t _P1 "0x9E3779B185EBCA87"
    uint64_t _P2 "0xC2B2AE3D27D4EB4F"
    uint64_t _P3 "0x165667B19E3779F9"
    uint64_t _P4 "0x85EBCA77C2B2AE63"
    uint64_t _P5 "0x27D4EB2F165667C5"


cdef inline uint64_t _rotl(uint64_t x, int r) noexcept nogil:
    return (x << r) | (x >> (64 - r))


cdef inline uint64_t _rd64(const unsigned char *p) noexcept nogil:
    return (
        <uint64_t>p[0]
        | (<uint64_t>p[1] << 8)
        | (<uint64_t>p[2] << 16)
        | (<uint64_t>p[3] << 24)
        | (<uint64_t>p[4] << 32)
        | (<uint64_t>p[5] << 40)
        | (<uint64_t>p[6] << 48)
        | (<uint64_t>p[7] << 56)
    )


cdef inline uint64_t _rd32(const unsigned char *p) noexcept nogil:
    return (
        <uint64_t>p[0]
        | (<uint64_t>p[1] << 8)
        | (<uint64_t>p[2] << 16)
        | (<uint64_t>p[3] << 24)
    )


# The buffer protocol directly, not a typed memoryview: a memoryview
# argument brings Cython's whole memoryview runtime into the module (about
# 100 KB of code and 18 KB of Python objects at import, paid by every
# server and client that loads codecs). The checks are the ones that
# `const unsigned char[::1]` made: C-contiguous (PyBUF_ND; the exporter
# raises BufferError), one dimension, items of format B, c or ?.
cdef int _check_byte_buffer(Py_buffer* view) except -1:
    cdef const char* fmt = view.format
    if view.ndim != 1:
        raise ValueError(
            f"Buffer has wrong number of dimensions (expected 1, got {view.ndim})"
        )
    if fmt == NULL:
        return 0
    if fmt[0] in b"@=<>!":
        fmt += 1
    if fmt[0] in b"Bc?" and fmt[1] == 0:
        return 0
    name = fmt.decode("ascii", "replace")
    name = {
        "b": "signed char", "h": "short", "H": "unsigned short", "i": "int",
        "I": "unsigned int", "l": "long", "L": "unsigned long",
        "q": "long long", "Q": "unsigned long long", "n": "Py_ssize_t",
        "N": "size_t", "f": "float", "d": "double",
    }.get(name, name)
    raise ValueError(
        f"Buffer dtype mismatch, expected 'const unsigned char' but got '{name}'"
    )


@cython.final
@cython.no_gc
cdef class xxh64:
    cdef PyMutex _lock
    cdef uint64_t v1, v2, v3, v4, total
    cdef unsigned char tail[32]
    cdef Py_ssize_t tail_len

    def __cinit__(self):
        memset(&self._lock, 0, sizeof(PyMutex))
        self.v1, self.v2, self.v3, self.v4 = _P1 + _P2, _P2, 0, -_P1

    def __init__(self, data=None):
        if data is not None:
            self.update(data)

    def update(self, data):
        cdef Py_buffer view
        if data is None:  # as a typed memoryview argument took it: no bytes
            return self
        PyObject_GetBuffer(data, &view, PyBUF_ND | PyBUF_FORMAT)
        try:
            _check_byte_buffer(&view)
            self._feed(<const unsigned char*>view.buf, view.len)
        finally:
            PyBuffer_Release(&view)
        return self

    cdef void _feed(self, const unsigned char* p, Py_ssize_t n) noexcept:
        if n == 0:
            return
        if n >= 4096:
            with nogil:
                PyMutex_Lock(&self._lock)
                self._feed_locked(p, n)
                PyMutex_Unlock(&self._lock)
        else:
            PyMutex_Lock(&self._lock)
            self._feed_locked(p, n)
            PyMutex_Unlock(&self._lock)

    cdef void _feed_locked(self, const unsigned char* p, Py_ssize_t n) noexcept nogil:
        cdef Py_ssize_t i = 0
        self.total += <uint64_t>n
        if n < 32 - self.tail_len:
            memcpy(self.tail + self.tail_len, p, <size_t>n)
            self.tail_len += n
        else:
            if self.tail_len:
                i = 32 - self.tail_len
                memcpy(self.tail + self.tail_len, p, <size_t>i)
                self._stripe(self.tail)
                self.tail_len = 0
            while i <= n - 32:
                self._stripe(p + i)
                i += 32
            if i < n:
                memcpy(self.tail, p + i, <size_t>(n - i))
                self.tail_len = n - i

    cdef inline void _stripe(self, const unsigned char *p) noexcept nogil:
        self.v1 = _rotl(self.v1 + _rd64(p) * _P2, 31) * _P1
        self.v2 = _rotl(self.v2 + _rd64(p + 8) * _P2, 31) * _P1
        self.v3 = _rotl(self.v3 + _rd64(p + 16) * _P2, 31) * _P1
        self.v4 = _rotl(self.v4 + _rd64(p + 24) * _P2, 31) * _P1

    cdef uint64_t _digest(self) noexcept:
        cdef uint64_t h
        PyMutex_Lock(&self._lock)
        h = self._digest_locked()
        PyMutex_Unlock(&self._lock)
        return h

    cdef uint64_t _digest_locked(self) noexcept nogil:
        cdef uint64_t h
        cdef Py_ssize_t n = self.tail_len, i = 0
        if self.total >= 32:
            h = _rotl(self.v1, 1) + _rotl(self.v2, 7) + _rotl(self.v3, 12) + _rotl(self.v4, 18)
            h ^= _rotl(self.v1 * _P2, 31) * _P1; h = h * _P1 + _P4
            h ^= _rotl(self.v2 * _P2, 31) * _P1; h = h * _P1 + _P4
            h ^= _rotl(self.v3 * _P2, 31) * _P1; h = h * _P1 + _P4
            h ^= _rotl(self.v4 * _P2, 31) * _P1; h = h * _P1 + _P4
        else:
            h = _P5
        h += self.total
        while i + 8 <= n:
            h ^= _rotl(_rd64(self.tail + i) * _P2, 31) * _P1
            h = _rotl(h, 27) * _P1 + _P4
            i += 8
        if i + 4 <= n:
            h ^= _rd32(self.tail + i) * _P1
            h = _rotl(h, 23) * _P2 + _P3
            i += 4
        while i < n:
            h ^= <uint64_t>self.tail[i] * _P5
            h = _rotl(h, 11) * _P1
            i += 1
        h ^= h >> 33; h *= _P2; h ^= h >> 29; h *= _P3; h ^= h >> 32
        return h

    def digest(self):
        return self._digest().to_bytes(8, "big")

    def intdigest(self):
        return self._digest()

    def hexdigest(self):
        return f"{self._digest():016x}"


# Make module-level Cython functions immortal (free-threaded builds).
if STARIO_FREE_THREADED:
    for _v in list(globals().values()):
        if type(_v) is type(brotli_compress) and getattr(_v, "__module__", None) == __name__:
            stario_immortalize_owned(<PyObject*>_v)
    del _v
