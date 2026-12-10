/* A flag that one thread sets and other threads read (free-threaded builds).

   A plain `int` written by one thread and read by another is a data race:
   the compiler may keep the read in a register, and on ARM the write may be
   seen out of order with the writes before it. These publish with a
   release store and read with an acquire load, so a thread that sees the
   flag set also sees what was written before it was set. Used for
   AppState's shutdown flag and the one-time malloc tuning. */

#ifndef STARIO_ATOMIC_H
#define STARIO_ATOMIC_H

#if defined(_MSC_VER) && !defined(__clang__)
#include <intrin.h>
static __inline int stario_flag_get(int* flag) {
    return (int)_InterlockedOr((volatile long*)flag, 0);
}
static __inline void stario_flag_set(int* flag, int value) {
    _InterlockedExchange((volatile long*)flag, (long)value);
}
#else
static inline int stario_flag_get(int* flag) {
    return __atomic_load_n(flag, __ATOMIC_ACQUIRE);
}
static inline void stario_flag_set(int* flag, int value) {
    __atomic_store_n(flag, value, __ATOMIC_RELEASE);
}
#endif

#endif
