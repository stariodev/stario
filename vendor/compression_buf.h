#ifndef STARIO_COMPRESSION_BUF_H
#define STARIO_COMPRESSION_BUF_H

#include <stddef.h>
#include <stdint.h>

typedef struct StarioBrotli StarioBrotli;
typedef struct StarioGzip StarioGzip;
typedef struct StarioZstd StarioZstd;

/* Borrowed output is valid until the next call on the same encoder, or free. */

StarioBrotli* stario_brotli_new(int level, int window_log, int lgblock);
StarioBrotli* stario_brotli_acquire(int level, int window_log, int lgblock);
int stario_brotli_block_borrowed(
    StarioBrotli* brotli,
    const unsigned char* in,
    size_t in_len,
    const unsigned char** out,
    size_t* out_len
);
int stario_brotli_finish_borrowed(
    StarioBrotli* brotli,
    const unsigned char* in,
    size_t in_len,
    const unsigned char** out,
    size_t* out_len
);
void stario_brotli_free(StarioBrotli* brotli);
void stario_brotli_release(StarioBrotli* brotli);
/* Whole body in one call, no stream state. Output is a per-thread scratch
   buffer valid until the next call on this thread. */
int stario_brotli_compress_borrowed(
    int level,
    int window_log,
    const unsigned char* in,
    size_t in_len,
    const unsigned char** out,
    size_t* out_len
);

StarioGzip* stario_gzip_new(int level, int window_bits, int mem_level);
StarioGzip* stario_gzip_acquire(int level, int window_bits, int mem_level);
int stario_gzip_block_borrowed(
    StarioGzip* gzip,
    const unsigned char* in,
    size_t in_len,
    const unsigned char** out,
    size_t* out_len
);
int stario_gzip_finish_borrowed(
    StarioGzip* gzip,
    const unsigned char* in,
    size_t in_len,
    const unsigned char** out,
    size_t* out_len
);
void stario_gzip_free(StarioGzip* gzip);
void stario_gzip_release(StarioGzip* gzip);

StarioZstd* stario_zstd_new(int level, int window_log, int hash_log, int chain_log);
StarioZstd* stario_zstd_acquire(int level, int window_log, int hash_log, int chain_log);
int stario_zstd_block_borrowed(
    StarioZstd* zstd,
    const unsigned char* in,
    size_t in_len,
    const unsigned char** out,
    size_t* out_len
);
int stario_zstd_finish_borrowed(
    StarioZstd* zstd,
    const unsigned char* in,
    size_t in_len,
    const unsigned char** out,
    size_t* out_len
);
void stario_zstd_free(StarioZstd* zstd);
void stario_zstd_release(StarioZstd* zstd);

typedef struct StarioBrotliDecoder StarioBrotliDecoder;
typedef struct StarioZstdDecoder StarioZstdDecoder;

/* Linked libbrotlidec, packed as BROTLI_MAKE_HEX_VERSION. */
uint32_t stario_brotli_decoder_version(void);

int stario_brotli_decompress_borrowed(
    const unsigned char* in,
    size_t in_len,
    const unsigned char** out,
    size_t* out_len
);
int stario_zstd_decompress_borrowed(
    const unsigned char* in,
    size_t in_len,
    const unsigned char** out,
    size_t* out_len
);

StarioBrotliDecoder* stario_brotli_decoder_new(void);
int stario_brotli_decoder_push_borrowed(
    StarioBrotliDecoder* decoder,
    const unsigned char* in,
    size_t in_len,
    const unsigned char** out,
    size_t* out_len
);
int stario_brotli_decoder_push_bounded(
    StarioBrotliDecoder* decoder,
    const unsigned char* in,
    size_t in_len,
    size_t max_out,
    size_t* consumed,
    const unsigned char** out,
    size_t* out_len
);
int stario_brotli_decoder_finished(const StarioBrotliDecoder* decoder);
void stario_brotli_decoder_free(StarioBrotliDecoder* decoder);

StarioZstdDecoder* stario_zstd_decoder_new(int window_log_max);
int stario_zstd_decoder_push_borrowed(
    StarioZstdDecoder* decoder,
    const unsigned char* in,
    size_t in_len,
    const unsigned char** out,
    size_t* out_len
);
int stario_zstd_decoder_push_bounded(
    StarioZstdDecoder* decoder,
    const unsigned char* in,
    size_t in_len,
    size_t max_out,
    size_t* consumed,
    const unsigned char** out,
    size_t* out_len
);
int stario_zstd_decoder_finished(const StarioZstdDecoder* decoder);
void stario_zstd_decoder_free(StarioZstdDecoder* decoder);

#define STARIO_CODECS_CAPSULE_NAME "stario_cython.codecs._C_API"

typedef struct StarioCodecsAPI {
    size_t struct_size;
    StarioBrotli* (*brotli_acquire)(int level, int window_log, int lgblock);
    int (*brotli_block_borrowed)(
        StarioBrotli* brotli,
        const unsigned char* in,
        size_t in_len,
        const unsigned char** out,
        size_t* out_len
    );
    int (*brotli_finish_borrowed)(
        StarioBrotli* brotli,
        const unsigned char* in,
        size_t in_len,
        const unsigned char** out,
        size_t* out_len
    );
    void (*brotli_release)(StarioBrotli* brotli);
    int (*brotli_compress_borrowed)(
        int level,
        int window_log,
        const unsigned char* in,
        size_t in_len,
        const unsigned char** out,
        size_t* out_len
    );
    StarioGzip* (*gzip_acquire)(int level, int window_bits, int mem_level);
    int (*gzip_block_borrowed)(
        StarioGzip* gzip,
        const unsigned char* in,
        size_t in_len,
        const unsigned char** out,
        size_t* out_len
    );
    int (*gzip_finish_borrowed)(
        StarioGzip* gzip,
        const unsigned char* in,
        size_t in_len,
        const unsigned char** out,
        size_t* out_len
    );
    void (*gzip_release)(StarioGzip* gzip);
    StarioZstd* (*zstd_acquire)(
        int level, int window_log, int hash_log, int chain_log
    );
    int (*zstd_block_borrowed)(
        StarioZstd* zstd,
        const unsigned char* in,
        size_t in_len,
        const unsigned char** out,
        size_t* out_len
    );
    int (*zstd_finish_borrowed)(
        StarioZstd* zstd,
        const unsigned char* in,
        size_t in_len,
        const unsigned char** out,
        size_t* out_len
    );
    void (*zstd_release)(StarioZstd* zstd);
} StarioCodecsAPI;

const StarioCodecsAPI* stario_codecs_api(void);

#endif
