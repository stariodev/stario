/* Immortal objects for free-threaded builds, the one copy of the rules:
   stario_cython.exchange (freeze, freeze_code, Shared, ...), markup (Tags,
   caches) and client (its module functions) include this header.

   An object that every thread reads becomes immortal, so Py_INCREF and Py_DECREF on it from any thread only read its
   refcount instead of writing one cache line that every core then fights
   over (docs/free-threading.md, "Shared markup objects are immortal").

   - Only a uniquely referenced object (no other thread can be changing its
     refcount): the check is made here, and a shared object is left alone.
   - Never a str: strings become immortal by interning (stario_shared_str).
   - A GC object is untracked first (a tracked one turns mortal again when
     its thread exits and a collection merges its refcount).
   - Before 3.15, Py_SET_REFCNT past UINT32_MAX from the owning thread sets
     the immortal refcount; a 32-bit Py_ssize_t cannot hold that value, so
     there nothing is made immortal.

   With the GIL every helper does nothing. An immortal object is never
   freed: only objects that live as long as the process go through here. */

#ifndef STARIO_IMMORTAL_H
#define STARIO_IMMORTAL_H

#include <Python.h>

#ifdef Py_GIL_DISABLED
#define STARIO_FREE_THREADED 1
#else
#define STARIO_FREE_THREADED 0
#endif

static inline int stario_is_immortal(PyObject* op) {
#if !defined(Py_GIL_DISABLED)
    (void)op;
    return 0;
#else
    return _Py_IsImmortal(op);
#endif
}

/* 1 when `op` is immortal afterwards; 0 when it was left as it is. */
static inline int stario_immortalize(PyObject* op) {
#if !defined(Py_GIL_DISABLED)
    (void)op;
    return 0;
#else
    if (PyUnicode_Check(op)) {
        return 0;
    }
#if PY_VERSION_HEX >= 0x030F0000
    if (_Py_IsImmortal(op)) {
        return 1;
    }
    return PyUnstable_SetImmortal(op);
#else
    if (PY_SSIZE_T_MAX <= _Py_IMMORTAL_REFCNT_LOCAL) {
        return 0;
    }
    if (_Py_IsImmortal(op)) {
        return 1;
    }
    if (!PyUnstable_Object_IsUniquelyReferenced(op)) {
        return 0;
    }
    if (PyObject_IS_GC(op) && PyObject_GC_IsTracked(op)) {
        PyObject_GC_UnTrack(op);
    }
    Py_SET_REFCNT(op, (Py_ssize_t)_Py_IMMORTAL_REFCNT_LOCAL + 1);
    return 1;
#endif
#endif
}

/* A code constant: like stario_immortalize, but the object may have more
   than one reference, as long as this thread made every one of them (it
   owns the object and no other thread ever took a reference: the shared
   refcount is zero). The compiler and marshal give one constant to several
   code objects of a module (`0.0`, the keyword names of a call), so such a
   constant is held by several `co_consts` tuples, all built by the thread
   that imports the module, before any other thread can run its code. Only
   the owner writes the local refcount, so no write races; an immortal
   object is never freed, so no thread can lose it either. */
static inline int stario_immortalize_owned(PyObject* op) {
#if !defined(Py_GIL_DISABLED)
    (void)op;
    return 0;
#else
    if (PyUnicode_Check(op)) {
        return 0;
    }
    if (_Py_IsImmortal(op)) {
        return 1;
    }
#if PY_VERSION_HEX >= 0x030F0000
    if (PyUnstable_SetImmortal(op)) {
        return 1;
    }
#endif
#if defined(_Py_IMMORTAL_REFCNT_LOCAL) && defined(_Py_REF_SHARED_SHIFT) && defined(_Py_REF_SHARED_FLAG_MASK)
    if (PY_SSIZE_T_MAX <= _Py_IMMORTAL_REFCNT_LOCAL) {
        return 0;
    }
    /* The shared field counts references taken by other threads (above
       its two flag bits). Only immortalize truly unshared objects owned by
       this thread: all shared flag bits (including _Py_REF_MAYBE_WEAKREF)
       must be zero, and the shared count must be zero or only the base
       that deferred reference counting puts there when the object is made
       (functions). */
    Py_ssize_t shared = _Py_atomic_load_ssize_relaxed(&op->ob_ref_shared);
    Py_ssize_t count = Py_ARITHMETIC_RIGHT_SHIFT(Py_ssize_t, shared, _Py_REF_SHARED_SHIFT);
    if (!_Py_IsOwnedByCurrentThread(op)
            || (shared & _Py_REF_SHARED_FLAG_MASK) != 0
            || (count != 0 && count != PY_SSIZE_T_MAX / 8)) {
        return 0;
    }
    if (PyObject_IS_GC(op) && PyObject_GC_IsTracked(op)) {
        PyObject_GC_UnTrack(op);
    }
    Py_SET_REFCNT(op, (Py_ssize_t)_Py_IMMORTAL_REFCNT_LOCAL + 1);
    return 1;
#else
    return 0;
#endif
#endif
}

/* A str that every thread reads (new reference; exact str only). Free-
   threaded builds: the interned copy, and interned strings are immortal
   there. The caller's own object is never interned in place: another
   thread may hold it. The object itself when it is immortal already, and
   with the GIL. */
static inline PyObject* stario_shared_str(PyObject* s) {
#ifdef Py_GIL_DISABLED
    PyObject* copy;
    if (_Py_IsImmortal(s)) {
        return Py_NewRef(s);
    }
    copy = PyUnicode_FromKindAndData(
        PyUnicode_KIND(s), PyUnicode_DATA(s), PyUnicode_GET_LENGTH(s));
    if (copy != NULL) {
        PyUnicode_InternInPlace(&copy);
    }
    return copy;
#else
    return Py_NewRef(s);
#endif
}

#endif
