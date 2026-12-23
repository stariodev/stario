#include "compression_buf.h"

#include <brotli/decode.h>
#include <brotli/encode.h>
#include <limits.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <zlib.h>
#include <zstd.h>
#include <zstd_errors.h>
#if defined(_WIN32)
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#else
#include <pthread.h>
#endif

#ifndef STARIO_BROTLI_HTTP_WINDOW
#define STARIO_BROTLI_HTTP_WINDOW 18
#endif

struct StarioBrotli {
    BrotliEncoderState* state;
    unsigned char* out;
    size_t out_cap;
    int finished;
    int level;
    int window_log;
    int lgblock;
};

struct StarioGzip {
    z_stream strm;
    unsigned char* out;
    size_t out_cap;
    int finished;
    int level;
    int window_bits;
    int mem_level;
};

struct StarioZstd {
    ZSTD_CCtx* cctx;
    unsigned char* out;
    size_t out_cap;
    int finished;
    int level;
    int window_log;
    int hash_log;
    int chain_log;
};

#define STARIO_CODEC_POOL_MAX 32
#define STARIO_RETAINED_OUTPUT_MAX (64 * 1024)

#if defined(_MSC_VER)
#define STARIO_TLS __declspec(thread)
#else
#define STARIO_TLS _Thread_local
#endif

/* Per-OS-thread pools and scratch buffers, freed automatically on thread exit. */
typedef struct StarioCodecTLS {
    StarioBrotli* brotli_pool[STARIO_CODEC_POOL_MAX];
    size_t brotli_pool_count;
    StarioGzip* gzip_pool[STARIO_CODEC_POOL_MAX];
    size_t gzip_pool_count;
    StarioZstd* zstd_pool[STARIO_CODEC_POOL_MAX];
    size_t zstd_pool_count;
    unsigned char* brotli_oneshot_scratch;
    size_t brotli_oneshot_scratch_cap;
    unsigned char* brotli_dec_scratch;
    size_t brotli_dec_scratch_cap;
    unsigned char* zstd_dec_scratch;
    size_t zstd_dec_scratch_cap;
    ZSTD_DCtx* zstd_dctx;
} StarioCodecTLS;

static STARIO_TLS StarioCodecTLS* stario_tls_cache = NULL;
static STARIO_TLS int stario_tls_destroyed = 0;

static void stario_codec_tls_free(StarioCodecTLS* tls) {
    size_t i;
    if (tls == NULL) {
        return;
    }
    for (i = 0; i < tls->brotli_pool_count; i++) {
        stario_brotli_free(tls->brotli_pool[i]);
    }
    for (i = 0; i < tls->gzip_pool_count; i++) {
        stario_gzip_free(tls->gzip_pool[i]);
    }
    for (i = 0; i < tls->zstd_pool_count; i++) {
        stario_zstd_free(tls->zstd_pool[i]);
    }
    free(tls->brotli_oneshot_scratch);
    free(tls->brotli_dec_scratch);
    free(tls->zstd_dec_scratch);
    if (tls->zstd_dctx != NULL) {
        ZSTD_freeDCtx(tls->zstd_dctx);
    }
    free(tls);
}

#if defined(_WIN32)
static INIT_ONCE stario_tls_once = INIT_ONCE_STATIC_INIT;
static DWORD stario_tls_fls_index = FLS_OUT_OF_INDEXES;

static VOID WINAPI stario_codec_tls_destroy(PVOID ptr) {
    stario_tls_cache = NULL;
    stario_tls_destroyed = 1;
    stario_codec_tls_free((StarioCodecTLS*)ptr);
}

static BOOL CALLBACK stario_tls_init_once(
    PINIT_ONCE once, PVOID param, PVOID* ctx
) {
    (void)once;
    (void)param;
    (void)ctx;
    stario_tls_fls_index = FlsAlloc(stario_codec_tls_destroy);
    return stario_tls_fls_index != FLS_OUT_OF_INDEXES;
}

static StarioCodecTLS* stario_codec_tls_get(void) {
    StarioCodecTLS* tls = stario_tls_cache;
    if (tls != NULL) {
        return tls;
    }
    if (stario_tls_destroyed) {
        return NULL;
    }
    if (!InitOnceExecuteOnce(&stario_tls_once, stario_tls_init_once, NULL, NULL)) {
        return NULL;
    }
    tls = (StarioCodecTLS*)calloc(1, sizeof(StarioCodecTLS));
    if (tls == NULL) {
        return NULL;
    }
    if (!FlsSetValue(stario_tls_fls_index, tls)) {
        free(tls);
        return NULL;
    }
    stario_tls_cache = tls;
    return tls;
}
#else
static pthread_once_t stario_tls_once = PTHREAD_ONCE_INIT;
static pthread_key_t stario_tls_key;
static int stario_tls_key_ok = 0;

static void stario_codec_tls_destroy(void* ptr) {
    stario_tls_cache = NULL;
    stario_tls_destroyed = 1;
    stario_codec_tls_free((StarioCodecTLS*)ptr);
}

static void stario_tls_init_once(void) {
    stario_tls_key_ok = (pthread_key_create(&stario_tls_key, stario_codec_tls_destroy) == 0);
}

static StarioCodecTLS* stario_codec_tls_get(void) {
    StarioCodecTLS* tls = stario_tls_cache;
    if (tls != NULL) {
        return tls;
    }
    if (stario_tls_destroyed) {
        return NULL;
    }
    pthread_once(&stario_tls_once, stario_tls_init_once);
    if (!stario_tls_key_ok) {
        return NULL;
    }
    tls = (StarioCodecTLS*)calloc(1, sizeof(StarioCodecTLS));
    if (tls == NULL) {
        return NULL;
    }
    if (pthread_setspecific(stario_tls_key, tls) != 0) {
        free(tls);
        return NULL;
    }
    stario_tls_cache = tls;
    return tls;
}
#endif

static void trim_scratch(unsigned char** buf, size_t* cap) {
    if (*cap > STARIO_RETAINED_OUTPUT_MAX * 4) {
        free(*buf);
        *buf = NULL;
        *cap = 0;
    }
}

static void trim_output(unsigned char** out, size_t* cap) {
    if (*cap > STARIO_RETAINED_OUTPUT_MAX) {
        free(*out);
        *out = NULL;
        *cap = 0;
    }
}

static int grow_buffer(unsigned char** buf, size_t* cap, size_t used) {
    size_t next_cap;
    unsigned char* next;

    if (*cap > SIZE_MAX / 2) {
        return -1;
    }
    next_cap = *cap < 256 ? 256 : *cap * 2;
    if (next_cap <= used) {
        if (used == SIZE_MAX) {
            return -1;
        }
        next_cap = used + 1;
    }
    next = (unsigned char*)realloc(*buf, next_cap);
    if (next == NULL) {
        return -1;
    }
    *buf = next;
    *cap = next_cap;
    return 0;
}

static int brotli_append(
    StarioBrotli* brotli,
    BrotliEncoderOperation operation,
    const unsigned char* in,
    size_t in_len,
    size_t* used
) {
    size_t available_in = in_len;
    size_t available_out;
    size_t previous_in;
    size_t previous_used;
    const unsigned char* next_in = in;
    unsigned char* next_out;

    for (;;) {
        if (
            *used == brotli->out_cap &&
            grow_buffer(&brotli->out, &brotli->out_cap, *used) != 0
        ) {
            return -1;
        }
        available_out = brotli->out_cap - *used;
        next_out = brotli->out + *used;
        previous_in = available_in;
        previous_used = *used;
        if (!BrotliEncoderCompressStream(
            brotli->state,
            operation,
            &available_in,
            &next_in,
            &available_out,
            &next_out,
            NULL
        )) {
            return -1;
        }
        *used = (size_t)(next_out - brotli->out);

        if (operation == BROTLI_OPERATION_FINISH) {
            if (BrotliEncoderIsFinished(brotli->state)) {
                brotli->finished = 1;
                break;
            }
        } else if (
            available_in == 0 &&
            !BrotliEncoderHasMoreOutput(brotli->state)
        ) {
            break;
        }

        if (available_in == previous_in && *used == previous_used) {
            return -1;
        }
    }
    return 0;
}

static int brotli_emit(
    StarioBrotli* brotli,
    BrotliEncoderOperation first,
    BrotliEncoderOperation flush,
    const unsigned char* in,
    size_t in_len,
    const unsigned char** out,
    size_t* out_len
) {
    size_t used = 0;

    if (
        brotli == NULL || brotli->state == NULL || brotli->finished ||
        out == NULL || out_len == NULL ||
        (in == NULL && in_len != 0)
    ) {
        return -1;
    }
    *out = NULL;
    *out_len = 0;
    if (brotli_append(brotli, first, in, in_len, &used) != 0) {
        return -1;
    }
    if (flush != first && brotli_append(brotli, flush, NULL, 0, &used) != 0) {
        return -1;
    }
    *out = brotli->out;
    *out_len = used;
    return 0;
}

static int brotli_start(
    StarioBrotli* brotli, int level, int window_log, int lgblock
) {
    uint32_t lgwin;
    brotli->state = BrotliEncoderCreateInstance(NULL, NULL, NULL);
    brotli->finished = 0;
    if (brotli->state == NULL) {
        return -1;
    }
    lgwin = window_log > 0 ? (uint32_t)window_log : STARIO_BROTLI_HTTP_WINDOW;
    if (
        !BrotliEncoderSetParameter(
            brotli->state, BROTLI_PARAM_QUALITY, (uint32_t)level
        ) ||
        !BrotliEncoderSetParameter(brotli->state, BROTLI_PARAM_LGWIN, lgwin) ||
        (lgblock > 0 &&
         !BrotliEncoderSetParameter(
             brotli->state, BROTLI_PARAM_LGBLOCK, (uint32_t)lgblock
         ))
    ) {
        BrotliEncoderDestroyInstance(brotli->state);
        brotli->state = NULL;
        return -1;
    }
    brotli->level = level;
    brotli->window_log = (int)lgwin;
    brotli->lgblock = lgblock;
    return 0;
}

StarioBrotli* stario_brotli_new(int level, int window_log, int lgblock) {
    StarioBrotli* brotli = (StarioBrotli*)calloc(1, sizeof(StarioBrotli));
    if (brotli == NULL || brotli_start(brotli, level, window_log, lgblock) != 0) {
        free(brotli);
        return NULL;
    }
    return brotli;
}

StarioBrotli* stario_brotli_acquire(int level, int window_log, int lgblock) {
    StarioBrotli* brotli;
    StarioCodecTLS* tls = stario_codec_tls_get();
    int resolved_window = window_log > 0 ? window_log : STARIO_BROTLI_HTTP_WINDOW;
    size_t i;
    if (tls != NULL) {
        for (i = 0; i < tls->brotli_pool_count; i++) {
            brotli = tls->brotli_pool[i];
            if (
                brotli->level == level && brotli->window_log == resolved_window &&
                brotli->lgblock == lgblock
            ) {
                tls->brotli_pool[i] = tls->brotli_pool[--tls->brotli_pool_count];
                if (brotli_start(brotli, level, resolved_window, lgblock) == 0) {
                    return brotli;
                }
                stario_brotli_free(brotli);
                return NULL;
            }
        }
    }
    return stario_brotli_new(level, resolved_window, lgblock);
}

int stario_brotli_block_borrowed(
    StarioBrotli* brotli,
    const unsigned char* in,
    size_t in_len,
    const unsigned char** out,
    size_t* out_len
) {
    return brotli_emit(
        brotli,
        BROTLI_OPERATION_PROCESS,
        BROTLI_OPERATION_FLUSH,
        in,
        in_len,
        out,
        out_len
    );
}

int stario_brotli_finish_borrowed(
    StarioBrotli* brotli,
    const unsigned char* in,
    size_t in_len,
    const unsigned char** out,
    size_t* out_len
) {
    return brotli_emit(
        brotli,
        BROTLI_OPERATION_FINISH,
        BROTLI_OPERATION_FINISH,
        in,
        in_len,
        out,
        out_len
    );
}

void stario_brotli_free(StarioBrotli* brotli) {
    if (brotli == NULL) {
        return;
    }
    if (brotli->state != NULL) {
        BrotliEncoderDestroyInstance(brotli->state);
    }
    free(brotli->out);
    free(brotli);
}

/* One-shot output for a complete body. Brotli has no encoder reset, so a
   pooled stream encoder is created and destroyed per response anyway; the
   one-shot API skips the stream state entirely and writes straight into
   the per-thread scratch buffer. Valid until the next one-shot call. */
int stario_brotli_compress_borrowed(
    int level,
    int window_log,
    const unsigned char* in,
    size_t in_len,
    const unsigned char** out,
    size_t* out_len
) {
    StarioCodecTLS* tls = stario_codec_tls_get();
    size_t need;
    size_t encoded;
    int lgwin = window_log > 0 ? window_log : STARIO_BROTLI_HTTP_WINDOW;

    if (tls == NULL || out == NULL || out_len == NULL || (in == NULL && in_len != 0)) {
        return -1;
    }
    *out = NULL;
    *out_len = 0;
    need = BrotliEncoderMaxCompressedSize(in_len);
    if (need == 0) {
        return -1;
    }
    /* Grow to fit; shrink again once a huge body has left so one large
       response does not pin its buffer on this thread for good. */
    if (
        tls->brotli_oneshot_scratch_cap < need ||
        (tls->brotli_oneshot_scratch_cap > STARIO_RETAINED_OUTPUT_MAX * 4 &&
         need <= STARIO_RETAINED_OUTPUT_MAX)
    ) {
        size_t cap = need < 4096 ? 4096 : need;
        unsigned char* next = (unsigned char*)realloc(tls->brotli_oneshot_scratch, cap);
        if (next == NULL) {
            return -1;
        }
        tls->brotli_oneshot_scratch = next;
        tls->brotli_oneshot_scratch_cap = cap;
    }
    encoded = tls->brotli_oneshot_scratch_cap;
    if (!BrotliEncoderCompress(
        level,
        lgwin,
        BROTLI_DEFAULT_MODE,
        in_len,
        in,
        &encoded,
        tls->brotli_oneshot_scratch
    )) {
        return -1;
    }
    *out = tls->brotli_oneshot_scratch;
    *out_len = encoded;
    return 0;
}

void stario_brotli_release(StarioBrotli* brotli) {
    StarioCodecTLS* tls;
    if (brotli == NULL) {
        return;
    }
    if (brotli->state != NULL) {
        BrotliEncoderDestroyInstance(brotli->state);
        brotli->state = NULL;
    }
    brotli->finished = 0;
    trim_output(&brotli->out, &brotli->out_cap);
    tls = stario_codec_tls_get();
    if (tls != NULL && tls->brotli_pool_count < STARIO_CODEC_POOL_MAX) {
        tls->brotli_pool[tls->brotli_pool_count++] = brotli;
    } else {
        stario_brotli_free(brotli);
    }
}

static int gzip_deflate(
    StarioGzip* gzip,
    int flush,
    const unsigned char* in,
    size_t in_len,
    const unsigned char** out,
    size_t* out_len
) {
    size_t used = 0;
    size_t remaining = in_len;
    size_t room;
    uInt take;
    int rc;

    if (
        gzip == NULL || gzip->finished ||
        out == NULL || out_len == NULL ||
        (in == NULL && in_len != 0)
    ) {
        return -1;
    }
    *out = NULL;
    *out_len = 0;
    /* zlib counts in uInt: feed inputs over 4 GiB in slices. */
    gzip->strm.next_in = (Bytef*)in;
    gzip->strm.avail_in = 0;
    for (;;) {
        if (gzip->strm.avail_in == 0 && remaining > 0) {
            take = remaining > UINT_MAX ? UINT_MAX : (uInt)remaining;
            gzip->strm.avail_in = take;
            remaining -= take;
        }
        if (
            used == gzip->out_cap &&
            grow_buffer(&gzip->out, &gzip->out_cap, used) != 0
        ) {
            return -1;
        }
        room = gzip->out_cap - used;
        gzip->strm.next_out = gzip->out + used;
        gzip->strm.avail_out = room > UINT_MAX ? UINT_MAX : (uInt)room;
        rc = deflate(&gzip->strm, remaining > 0 ? Z_NO_FLUSH : flush);
        used = (size_t)(gzip->strm.next_out - gzip->out);
        if (rc == Z_STREAM_END) {
            gzip->finished = 1;
            break;
        }
        if (rc != Z_OK) {
            return -1;
        }
        if (
            flush != Z_FINISH &&
            gzip->strm.avail_in == 0 && remaining == 0 &&
            gzip->strm.avail_out > 0
        ) {
            break;
        }
    }
    *out = gzip->out;
    *out_len = used;
    return 0;
}

StarioGzip* stario_gzip_new(int level, int window_bits, int mem_level) {
    StarioGzip* gzip = (StarioGzip*)malloc(sizeof(StarioGzip));
    int resolved_mem = mem_level > 0 ? mem_level : 8;

    if (gzip == NULL) {
        return NULL;
    }
    memset(&gzip->strm, 0, sizeof(gzip->strm));
    if (deflateInit2(
        &gzip->strm,
        level,
        Z_DEFLATED,
        16 + window_bits,
        resolved_mem,
        Z_DEFAULT_STRATEGY
    ) != Z_OK) {
        free(gzip);
        return NULL;
    }
    gzip->out = NULL;
    gzip->out_cap = 0;
    gzip->finished = 0;
    gzip->level = level;
    gzip->window_bits = window_bits;
    gzip->mem_level = resolved_mem;
    return gzip;
}

StarioGzip* stario_gzip_acquire(int level, int window_bits, int mem_level) {
    StarioGzip* gzip;
    StarioCodecTLS* tls = stario_codec_tls_get();
    int resolved_mem = mem_level > 0 ? mem_level : 8;
    size_t i;
    if (tls != NULL) {
        for (i = 0; i < tls->gzip_pool_count; i++) {
            gzip = tls->gzip_pool[i];
            if (
                gzip->level == level && gzip->window_bits == window_bits &&
                gzip->mem_level == resolved_mem
            ) {
                tls->gzip_pool[i] = tls->gzip_pool[--tls->gzip_pool_count];
                if (deflateReset(&gzip->strm) != Z_OK) {
                    stario_gzip_free(gzip);
                    return NULL;
                }
                gzip->finished = 0;
                return gzip;
            }
        }
    }
    return stario_gzip_new(level, window_bits, resolved_mem);
}

int stario_gzip_block_borrowed(
    StarioGzip* gzip,
    const unsigned char* in,
    size_t in_len,
    const unsigned char** out,
    size_t* out_len
) {
    return gzip_deflate(gzip, Z_SYNC_FLUSH, in, in_len, out, out_len);
}

int stario_gzip_finish_borrowed(
    StarioGzip* gzip,
    const unsigned char* in,
    size_t in_len,
    const unsigned char** out,
    size_t* out_len
) {
    return gzip_deflate(gzip, Z_FINISH, in, in_len, out, out_len);
}

void stario_gzip_free(StarioGzip* gzip) {
    if (gzip == NULL) {
        return;
    }
    deflateEnd(&gzip->strm);
    free(gzip->out);
    free(gzip);
}

void stario_gzip_release(StarioGzip* gzip) {
    StarioCodecTLS* tls;
    if (gzip == NULL) {
        return;
    }
    trim_output(&gzip->out, &gzip->out_cap);
    tls = stario_codec_tls_get();
    if (tls != NULL && tls->gzip_pool_count < STARIO_CODEC_POOL_MAX) {
        tls->gzip_pool[tls->gzip_pool_count++] = gzip;
    } else {
        stario_gzip_free(gzip);
    }
}

static int zstd_start(
    StarioZstd* zstd, int level, int window_log, int hash_log, int chain_log
) {
    if (zstd->cctx == NULL) {
        zstd->cctx = ZSTD_createCCtx();
        if (zstd->cctx == NULL) {
            return -1;
        }
    } else if (ZSTD_isError(
        ZSTD_CCtx_reset(zstd->cctx, ZSTD_reset_session_and_parameters)
    )) {
        return -1;
    }
    zstd->finished = 0;
    if (ZSTD_isError(
        ZSTD_CCtx_setParameter(zstd->cctx, ZSTD_c_compressionLevel, level)
    )) {
        return -1;
    }
    /* 0 keeps libzstd's default for each parameter. */
    if (
        (window_log > 0 &&
         ZSTD_isError(
             ZSTD_CCtx_setParameter(zstd->cctx, ZSTD_c_windowLog, window_log)
         )) ||
        (hash_log > 0 &&
         ZSTD_isError(
             ZSTD_CCtx_setParameter(zstd->cctx, ZSTD_c_hashLog, hash_log)
         )) ||
        (chain_log > 0 &&
         ZSTD_isError(
             ZSTD_CCtx_setParameter(zstd->cctx, ZSTD_c_chainLog, chain_log)
         ))
    ) {
        return -1;
    }
    zstd->level = level;
    zstd->window_log = window_log;
    zstd->hash_log = hash_log;
    zstd->chain_log = chain_log;
    return 0;
}

static int ensure_cap(unsigned char** buf, size_t* cap, size_t need);

static int zstd_emit(
    StarioZstd* zstd,
    ZSTD_EndDirective end_op,
    const unsigned char* in,
    size_t in_len,
    const unsigned char** out,
    size_t* out_len
) {
    ZSTD_inBuffer input;
    ZSTD_outBuffer output;
    size_t used = 0;
    size_t remaining;
    size_t previous_in;
    size_t previous_used;

    if (
        zstd == NULL || zstd->cctx == NULL || zstd->finished ||
        out == NULL || out_len == NULL ||
        (in == NULL && in_len != 0)
    ) {
        return -1;
    }
    *out = NULL;
    *out_len = 0;

    input.src = in;
    input.size = in_len;
    input.pos = 0;

    if (end_op == ZSTD_e_end && in_len > 0) {
        size_t bound = ZSTD_compressBound(in_len);
        if (bound > 2 * 1024 * 1024) {
            bound = 2 * 1024 * 1024;
        }
        if (bound > zstd->out_cap && ensure_cap(&zstd->out, &zstd->out_cap, bound) != 0) {
            return -1;
        }
    }

    for (;;) {
        if (
            used == zstd->out_cap &&
            grow_buffer(&zstd->out, &zstd->out_cap, used) != 0
        ) {
            return -1;
        }
        output.dst = zstd->out;
        output.size = zstd->out_cap;
        output.pos = used;
        previous_in = input.pos;
        previous_used = used;
        remaining = ZSTD_compressStream2(zstd->cctx, &output, &input, end_op);
        if (ZSTD_isError(remaining)) {
            return -1;
        }
        used = output.pos;
        if (end_op == ZSTD_e_end) {
            if (remaining == 0) {
                zstd->finished = 1;
                break;
            }
        } else if (input.pos == input.size && remaining == 0) {
            break;
        }
        if (input.pos == previous_in && used == previous_used) {
            return -1;
        }
    }
    *out = zstd->out;
    *out_len = used;
    return 0;
}

StarioZstd* stario_zstd_new(int level, int window_log, int hash_log, int chain_log) {
    StarioZstd* zstd = (StarioZstd*)calloc(1, sizeof(StarioZstd));
    if (zstd == NULL || zstd_start(zstd, level, window_log, hash_log, chain_log) != 0) {
        if (zstd != NULL) {
            ZSTD_freeCCtx(zstd->cctx);
        }
        free(zstd);
        return NULL;
    }
    return zstd;
}

StarioZstd* stario_zstd_acquire(int level, int window_log, int hash_log, int chain_log) {
    StarioZstd* zstd;
    StarioCodecTLS* tls = stario_codec_tls_get();
    size_t i;
    if (tls != NULL) {
        for (i = 0; i < tls->zstd_pool_count; i++) {
            zstd = tls->zstd_pool[i];
            if (
                zstd->level == level && zstd->window_log == window_log &&
                zstd->hash_log == hash_log && zstd->chain_log == chain_log
            ) {
                tls->zstd_pool[i] = tls->zstd_pool[--tls->zstd_pool_count];
                if (
                    zstd->cctx != NULL &&
                    !ZSTD_isError(
                        ZSTD_CCtx_reset(zstd->cctx, ZSTD_reset_session_only)
                    )
                ) {
                    zstd->finished = 0;
                    return zstd;
                }
                stario_zstd_free(zstd);
                return NULL;
            }
        }
    }
    return stario_zstd_new(level, window_log, hash_log, chain_log);
}

int stario_zstd_block_borrowed(
    StarioZstd* zstd,
    const unsigned char* in,
    size_t in_len,
    const unsigned char** out,
    size_t* out_len
) {
    return zstd_emit(zstd, ZSTD_e_flush, in, in_len, out, out_len);
}

int stario_zstd_finish_borrowed(
    StarioZstd* zstd,
    const unsigned char* in,
    size_t in_len,
    const unsigned char** out,
    size_t* out_len
) {
    return zstd_emit(zstd, ZSTD_e_end, in, in_len, out, out_len);
}

void stario_zstd_free(StarioZstd* zstd) {
    if (zstd == NULL) {
        return;
    }
    ZSTD_freeCCtx(zstd->cctx);
    free(zstd->out);
    free(zstd);
}

void stario_zstd_release(StarioZstd* zstd) {
    StarioCodecTLS* tls;
    if (zstd == NULL) {
        return;
    }
    trim_output(&zstd->out, &zstd->out_cap);
    tls = stario_codec_tls_get();
    if (tls != NULL && tls->zstd_pool_count < STARIO_CODEC_POOL_MAX) {
        tls->zstd_pool[tls->zstd_pool_count++] = zstd;
    } else {
        stario_zstd_free(zstd);
    }
}

struct StarioBrotliDecoder {
    BrotliDecoderState* state;
    unsigned char* out;
    size_t out_cap;
    int finished;
};

struct StarioZstdDecoder {
    ZSTD_DCtx* dctx;
    unsigned char* out;
    size_t out_cap;
    int finished;
    /* The bounded push checks each frame's declared content size against
       its output, whatever the split of the input: the first header bytes
       of the frame, its size once known, and what it produced so far. */
    unsigned char hdr[18];
    size_t hdr_len;
    int size_state; /* 0: reading the header, 1: size known, 2: no size */
    unsigned long long size;
    unsigned long long produced;
};

static int brotli_decode_into(
    BrotliDecoderState* state,
    unsigned char** buf,
    size_t* cap,
    const unsigned char* in,
    size_t in_len,
    size_t* used,
    int* finished
) {
    size_t available_in = in_len;
    const unsigned char* next_in = in;
    BrotliDecoderResult rc;

    *used = 0;
    for (;;) {
        size_t available_out;
        unsigned char* next_out;
        if (
            *used == *cap &&
            grow_buffer(buf, cap, *used) != 0
        ) {
            return -1;
        }
        available_out = *cap - *used;
        next_out = *buf + *used;
        rc = BrotliDecoderDecompressStream(
            state,
            &available_in,
            &next_in,
            &available_out,
            &next_out,
            NULL
        );
        *used = (size_t)(next_out - *buf);
        if (rc == BROTLI_DECODER_RESULT_SUCCESS) {
            *finished = 1;
            /* Bytes after the last meta-block are not part of the stream;
               the reference decoder rejects them too. */
            return available_in == 0 ? 0 : -1;
        }
        if (rc == BROTLI_DECODER_RESULT_NEEDS_MORE_INPUT) {
            return 0;
        }
        if (rc == BROTLI_DECODER_RESULT_NEEDS_MORE_OUTPUT) {
            if (grow_buffer(buf, cap, *used) != 0) {
                return -1;
            }
            continue;
        }
        return -1;
    }
}

/* -2 for a frame whose window is over the decoder's windowLogMax, -1 for
   any other error. */
static int zstd_failure(size_t code) {
    return ZSTD_getErrorCode(code) == ZSTD_error_frameParameter_windowTooLarge
        ? -2
        : -1;
}

static int zstd_decode_into(
    ZSTD_DCtx* dctx,
    unsigned char** buf,
    size_t* cap,
    const unsigned char* in,
    size_t in_len,
    size_t* used,
    int* finished
) {
    ZSTD_inBuffer input;
    ZSTD_outBuffer output;
    size_t remaining;

    input.src = in;
    input.size = in_len;
    input.pos = 0;
    *used = 0;
    /* A zstd stream is any number of frames (RFC 8878 3): finished means
       the input ended exactly at the end of a frame. */
    if (in_len > 0) {
        *finished = 0;
    }
    for (;;) {
        size_t prev_in;
        size_t prev_used;
        if (
            *used == *cap &&
            grow_buffer(buf, cap, *used) != 0
        ) {
            return -1;
        }
        output.dst = *buf;
        output.size = *cap;
        output.pos = *used;
        prev_in = input.pos;
        prev_used = *used;
        remaining = ZSTD_decompressStream(dctx, &output, &input);
        if (ZSTD_isError(remaining)) {
            return zstd_failure(remaining);
        }
        *used = output.pos;
        if (remaining == 0) {
            /* Frame complete and flushed; the next byte starts a new frame. */
            if (input.pos == input.size) {
                *finished = 1;
                return 0;
            }
            if (input.pos == prev_in && *used == prev_used) {
                return -1;
            }
            continue;
        }
        if (input.pos == input.size && output.pos < output.size) {
            return 0;
        }
        if (output.pos == output.size) {
            if (grow_buffer(buf, cap, *used) != 0) {
                return -1;
            }
            continue;
        }
        if (input.pos == prev_in && *used == prev_used) {
            return -1;
        }
    }
}

/* Bounded pushes: decode at most max_out bytes (max_out > 0) and report how
   much input was taken. A caller that counts decoded bytes against a limit
   calls again with the rest of the input (or none, to drain what the
   decoder holds) while the output came back full; a small compressed body
   can then never expand past the limit in one call. */
static int ensure_cap(unsigned char** buf, size_t* cap, size_t need) {
    unsigned char* next;
    if (*cap >= need) {
        return 0;
    }
    next = (unsigned char*)realloc(*buf, need);
    if (next == NULL) {
        return -1;
    }
    *buf = next;
    *cap = need;
    return 0;
}

int stario_brotli_decoder_push_bounded(
    StarioBrotliDecoder* decoder,
    const unsigned char* in,
    size_t in_len,
    size_t max_out,
    size_t* consumed,
    const unsigned char** out,
    size_t* out_len
) {
    size_t available_in = in_len;
    const unsigned char* next_in = in;
    size_t available_out;
    unsigned char* next_out;
    BrotliDecoderResult rc;

    if (
        decoder == NULL || decoder->state == NULL || max_out == 0 ||
        consumed == NULL || out == NULL || out_len == NULL ||
        (in == NULL && in_len != 0)
    ) {
        return -1;
    }
    *out = NULL;
    *out_len = 0;
    *consumed = 0;
    if (decoder->finished) {
        return in_len == 0 ? 0 : -1;
    }
    size_t used = 0;
    for (;;) {
        size_t step_cap;
        size_t prev_in = available_in;
        size_t prev_used = used;
        if (used == decoder->out_cap) {
            size_t next_cap = decoder->out_cap ? decoder->out_cap * 2 : 16384;
            if (next_cap < used + 1 || next_cap > max_out) {
                next_cap = max_out;
            }
            if (ensure_cap(&decoder->out, &decoder->out_cap, next_cap) != 0) {
                return -1;
            }
        }
        step_cap = decoder->out_cap < max_out ? decoder->out_cap : max_out;
        available_out = step_cap - used;
        next_out = decoder->out + used;
        rc = BrotliDecoderDecompressStream(
            decoder->state, &available_in, &next_in, &available_out, &next_out, NULL
        );
        used = step_cap - available_out;
        if (rc == BROTLI_DECODER_RESULT_SUCCESS) {
            decoder->finished = 1;
            *consumed = in_len - available_in;
            *out = decoder->out;
            *out_len = used;
            return available_in == 0 ? 0 : -1;
        }
        if (rc == BROTLI_DECODER_RESULT_NEEDS_MORE_INPUT) {
            break;
        }
        if (rc == BROTLI_DECODER_RESULT_NEEDS_MORE_OUTPUT) {
            if (used >= max_out) {
                break;
            }
            if (available_in == prev_in && used == prev_used) {
                if (decoder->out_cap >= max_out) {
                    return -1;
                }
                size_t next_cap = decoder->out_cap ? decoder->out_cap * 2 : 16384;
                if (next_cap <= decoder->out_cap || next_cap > max_out) {
                    next_cap = max_out;
                }
                if (ensure_cap(&decoder->out, &decoder->out_cap, next_cap) != 0) {
                    return -1;
                }
            }
            continue;
        }
        *consumed = in_len - available_in;
        *out = decoder->out;
        *out_len = used;
        return -1;
    }
    *consumed = in_len - available_in;
    *out = decoder->out;
    *out_len = used;
    return 0;
}

static void zstd_track(
    StarioZstdDecoder* decoder,
    const unsigned char* consumed,
    size_t consumed_len,
    size_t produced
) {
    unsigned long long size;
    size_t take;

    decoder->produced += produced;
    if (decoder->size_state != 0 || consumed_len == 0) {
        return;
    }
    take = sizeof(decoder->hdr) - decoder->hdr_len;
    if (take > consumed_len) {
        take = consumed_len;
    }
    memcpy(decoder->hdr + decoder->hdr_len, consumed, take);
    decoder->hdr_len += take;
    size = ZSTD_getFrameContentSize(decoder->hdr, decoder->hdr_len);
    if (size != ZSTD_CONTENTSIZE_ERROR) {
        decoder->size = size;
        decoder->size_state = 1;
    } else if (decoder->hdr_len == sizeof(decoder->hdr)) {
        decoder->size_state = 2; /* zstd itself reports a bad header */
    }
}

/* A frame ended: its output must match the size its header declared. */
static int zstd_frame_end(StarioZstdDecoder* decoder) {
    int ok = !(
        decoder->size_state == 1 &&
        decoder->size != ZSTD_CONTENTSIZE_UNKNOWN &&
        decoder->size != decoder->produced
    );
    decoder->hdr_len = 0;
    decoder->size_state = 0;
    decoder->produced = 0;
    return ok ? 0 : -1;
}

int stario_zstd_decoder_push_bounded(
    StarioZstdDecoder* decoder,
    const unsigned char* in,
    size_t in_len,
    size_t max_out,
    size_t* consumed,
    const unsigned char** out,
    size_t* out_len
) {
    ZSTD_inBuffer input;
    ZSTD_outBuffer output;
    size_t remaining;

    if (
        decoder == NULL || decoder->dctx == NULL || max_out == 0 ||
        consumed == NULL || out == NULL || out_len == NULL ||
        (in == NULL && in_len != 0)
    ) {
        return -1;
    }
    *out = NULL;
    *out_len = 0;
    *consumed = 0;
    input.src = in;
    input.size = in_len;
    input.pos = 0;
    output.pos = 0;
    if (in_len > 0) {
        decoder->finished = 0;
    }
    while (output.pos < max_out) {
        size_t in_before = input.pos;
        size_t out_before = output.pos;
        if (output.pos == decoder->out_cap) {
            size_t next_cap = decoder->out_cap ? decoder->out_cap * 2 : 16384;
            if (next_cap < output.pos + 1 || next_cap > max_out) {
                next_cap = max_out;
            }
            if (ensure_cap(&decoder->out, &decoder->out_cap, next_cap) != 0) {
                return -1;
            }
        }
        output.dst = decoder->out;
        output.size = decoder->out_cap < max_out ? decoder->out_cap : max_out;
        /* While a frame header is read, zstd gets one byte per call: when
           a whole frame is in one call, zstd takes a single-pass shortcut
           that checks more than its streaming path, so the outcome would
           depend on how the input was split. */
        input.size = (decoder->size_state == 0 && in_len - input.pos > 1)
            ? input.pos + 1
            : in_len;
        remaining = ZSTD_decompressStream(decoder->dctx, &output, &input);
        input.size = in_len;
        if (ZSTD_isError(remaining)) {
            return zstd_failure(remaining);
        }
        zstd_track(
            decoder,
            in + in_before,
            input.pos - in_before,
            output.pos - out_before
        );
        if (remaining == 0 && zstd_frame_end(decoder) != 0) {
            return -1;
        }
        if (remaining == 0 && input.pos == input.size) {
            decoder->finished = 1;
            break;
        }
        if (input.pos == input.size && output.pos < output.size) {
            break;
        }
        if (input.pos == in_before && output.pos == out_before) {
            return -1;
        }
    }
    *consumed = input.pos;
    *out = decoder->out;
    *out_len = output.pos;
    return 0;
}

uint32_t stario_brotli_decoder_version(void) {
    return BrotliDecoderVersion();
}

int stario_brotli_decompress_borrowed(
    const unsigned char* in,
    size_t in_len,
    const unsigned char** out,
    size_t* out_len
) {
    StarioCodecTLS* tls = stario_codec_tls_get();
    BrotliDecoderState* state;
    size_t used = 0;
    int finished = 0;

    if (tls == NULL || out == NULL || out_len == NULL || (in == NULL && in_len != 0)) {
        return -1;
    }
    *out = NULL;
    *out_len = 0;
    trim_scratch(&tls->brotli_dec_scratch, &tls->brotli_dec_scratch_cap);
    state = BrotliDecoderCreateInstance(NULL, NULL, NULL);
    if (state == NULL) {
        return -1;
    }
    if (
        brotli_decode_into(
            state,
            &tls->brotli_dec_scratch,
            &tls->brotli_dec_scratch_cap,
            in,
            in_len,
            &used,
            &finished
        ) != 0 ||
        !finished
    ) {
        BrotliDecoderDestroyInstance(state);
        return -1;
    }
    BrotliDecoderDestroyInstance(state);
    *out = tls->brotli_dec_scratch;
    *out_len = used;
    return 0;
}

int stario_zstd_decompress_borrowed(
    const unsigned char* in,
    size_t in_len,
    const unsigned char** out,
    size_t* out_len
) {
    StarioCodecTLS* tls = stario_codec_tls_get();
    ZSTD_DCtx* dctx;
    size_t used = 0;
    int finished = 0;

    if (tls == NULL || out == NULL || out_len == NULL || (in == NULL && in_len != 0)) {
        return -1;
    }
    *out = NULL;
    *out_len = 0;
    trim_scratch(&tls->zstd_dec_scratch, &tls->zstd_dec_scratch_cap);
    dctx = tls->zstd_dctx;
    if (dctx == NULL) {
        dctx = ZSTD_createDCtx();
        if (dctx == NULL) {
            return -1;
        }
        tls->zstd_dctx = dctx;
    } else if (ZSTD_isError(ZSTD_DCtx_reset(dctx, ZSTD_reset_session_only))) {
        return -1;
    }
    if (
        zstd_decode_into(
            dctx,
            &tls->zstd_dec_scratch,
            &tls->zstd_dec_scratch_cap,
            in,
            in_len,
            &used,
            &finished
        ) != 0 ||
        !finished
    ) {
        if (ZSTD_sizeof_DCtx(dctx) > 1024 * 1024) {
            ZSTD_freeDCtx(dctx);
            tls->zstd_dctx = NULL;
        }
        return -1;
    }
    if (ZSTD_sizeof_DCtx(dctx) > 1024 * 1024) {
        ZSTD_freeDCtx(dctx);
        tls->zstd_dctx = NULL;
    }
    *out = tls->zstd_dec_scratch;
    *out_len = used;
    return 0;
}

StarioBrotliDecoder* stario_brotli_decoder_new(void) {
    StarioBrotliDecoder* decoder = (StarioBrotliDecoder*)calloc(
        1, sizeof(StarioBrotliDecoder)
    );
    if (decoder == NULL) {
        return NULL;
    }
    decoder->state = BrotliDecoderCreateInstance(NULL, NULL, NULL);
    if (decoder->state == NULL) {
        free(decoder);
        return NULL;
    }
    return decoder;
}

int stario_brotli_decoder_push_borrowed(
    StarioBrotliDecoder* decoder,
    const unsigned char* in,
    size_t in_len,
    const unsigned char** out,
    size_t* out_len
) {
    size_t used = 0;

    if (
        decoder == NULL || decoder->state == NULL ||
        out == NULL || out_len == NULL ||
        (in == NULL && in_len != 0)
    ) {
        return -1;
    }
    *out = NULL;
    *out_len = 0;
    if (
        brotli_decode_into(
            decoder->state,
            &decoder->out,
            &decoder->out_cap,
            in,
            in_len,
            &used,
            &decoder->finished
        ) != 0
    ) {
        return -1;
    }
    *out = decoder->out;
    *out_len = used;
    return 0;
}

int stario_brotli_decoder_finished(const StarioBrotliDecoder* decoder) {
    return decoder != NULL && decoder->finished;
}

void stario_brotli_decoder_free(StarioBrotliDecoder* decoder) {
    if (decoder == NULL) {
        return;
    }
    if (decoder->state != NULL) {
        BrotliDecoderDestroyInstance(decoder->state);
    }
    free(decoder->out);
    free(decoder);
}

StarioZstdDecoder* stario_zstd_decoder_new(int window_log_max) {
    StarioZstdDecoder* decoder = (StarioZstdDecoder*)calloc(
        1, sizeof(StarioZstdDecoder)
    );
    if (decoder == NULL) {
        return NULL;
    }
    decoder->dctx = ZSTD_createDCtx();
    if (decoder->dctx == NULL) {
        free(decoder);
        return NULL;
    }
    /* 0 keeps libzstd's limit (2^27). A frame that asks for a larger window
       fails at its header (ZSTD_error_frameParameter_windowTooLarge), before
       any window memory is taken. */
    if (
        window_log_max > 0 &&
        ZSTD_isError(
            ZSTD_DCtx_setParameter(decoder->dctx, ZSTD_d_windowLogMax, window_log_max)
        )
    ) {
        ZSTD_freeDCtx(decoder->dctx);
        free(decoder);
        return NULL;
    }
    return decoder;
}

int stario_zstd_decoder_push_borrowed(
    StarioZstdDecoder* decoder,
    const unsigned char* in,
    size_t in_len,
    const unsigned char** out,
    size_t* out_len
) {
    size_t used = 0;
    int failed;

    if (
        decoder == NULL || decoder->dctx == NULL ||
        out == NULL || out_len == NULL ||
        (in == NULL && in_len != 0)
    ) {
        return -1;
    }
    *out = NULL;
    *out_len = 0;
    /* Unbounded mode bypasses bounded frame-size tracking: disable it for
       any in-progress frame so mixing max_length=0 and max_length>0 never
       compares a partial count or feeds mid-frame bytes as a header. */
    if (in_len > 0) {
        decoder->hdr_len = 0;
        decoder->size_state = 2;
        decoder->produced = 0;
    }
    failed = zstd_decode_into(
        decoder->dctx,
        &decoder->out,
        &decoder->out_cap,
        in,
        in_len,
        &used,
        &decoder->finished
    );
    if (failed != 0) {
        return failed;
    }
    if (decoder->finished) {
        decoder->hdr_len = 0;
        decoder->size_state = 0;
        decoder->produced = 0;
    } else if (used > 0) {
        decoder->hdr_len = 0;
        decoder->size_state = 2;
        decoder->produced = 0;
    }
    *out = decoder->out;
    *out_len = used;
    return 0;
}

int stario_zstd_decoder_finished(const StarioZstdDecoder* decoder) {
    return decoder != NULL && decoder->finished;
}

void stario_zstd_decoder_free(StarioZstdDecoder* decoder) {
    if (decoder == NULL) {
        return;
    }
    ZSTD_freeDCtx(decoder->dctx);
    free(decoder->out);
    free(decoder);
}

static const StarioCodecsAPI stario_codecs_api_table = {
    sizeof(StarioCodecsAPI),
    stario_brotli_acquire,
    stario_brotli_block_borrowed,
    stario_brotli_finish_borrowed,
    stario_brotli_release,
    stario_brotli_compress_borrowed,
    stario_gzip_acquire,
    stario_gzip_block_borrowed,
    stario_gzip_finish_borrowed,
    stario_gzip_release,
    stario_zstd_acquire,
    stario_zstd_block_borrowed,
    stario_zstd_finish_borrowed,
    stario_zstd_release,
};

const StarioCodecsAPI* stario_codecs_api(void) {
    return &stario_codecs_api_table;
}
