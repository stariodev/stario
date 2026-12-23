from libc.stddef cimport size_t
from libc.stdint cimport uint32_t

cdef extern from "compression_buf.h":
    ctypedef struct StarioBrotli:
        pass

    StarioBrotli* stario_brotli_acquire(int level, int window_log, int lgblock)
    int stario_brotli_block_borrowed(
        StarioBrotli* brotli,
        const unsigned char* data,
        size_t in_len,
        const unsigned char** out,
        size_t* out_len,
    )
    int stario_brotli_finish_borrowed(
        StarioBrotli* brotli,
        const unsigned char* data,
        size_t in_len,
        const unsigned char** out,
        size_t* out_len,
    )
    void stario_brotli_release(StarioBrotli* brotli)
    int stario_brotli_compress_borrowed(
        int level,
        int window_log,
        const unsigned char* data,
        size_t in_len,
        const unsigned char** out,
        size_t* out_len,
    ) noexcept nogil

    ctypedef struct StarioGzip:
        pass

    StarioGzip* stario_gzip_acquire(int level, int window_bits, int mem_level)
    int stario_gzip_block_borrowed(
        StarioGzip* gzip,
        const unsigned char* data,
        size_t in_len,
        const unsigned char** out,
        size_t* out_len,
    )
    int stario_gzip_finish_borrowed(
        StarioGzip* gzip,
        const unsigned char* data,
        size_t in_len,
        const unsigned char** out,
        size_t* out_len,
    )
    void stario_gzip_release(StarioGzip* gzip)

    ctypedef struct StarioZstd:
        pass

    StarioZstd* stario_zstd_acquire(
        int level, int window_log, int hash_log, int chain_log
    )
    int stario_zstd_block_borrowed(
        StarioZstd* zstd,
        const unsigned char* data,
        size_t in_len,
        const unsigned char** out,
        size_t* out_len,
    )
    int stario_zstd_finish_borrowed(
        StarioZstd* zstd,
        const unsigned char* data,
        size_t in_len,
        const unsigned char** out,
        size_t* out_len,
    ) noexcept nogil
    void stario_zstd_release(StarioZstd* zstd)

    uint32_t stario_brotli_decoder_version()
    int stario_brotli_decompress_borrowed(
        const unsigned char* data,
        size_t in_len,
        const unsigned char** out,
        size_t* out_len,
    ) noexcept nogil
    int stario_zstd_decompress_borrowed(
        const unsigned char* data,
        size_t in_len,
        const unsigned char** out,
        size_t* out_len,
    ) noexcept nogil

    ctypedef struct StarioBrotliDecoder:
        pass

    StarioBrotliDecoder* stario_brotli_decoder_new()
    int stario_brotli_decoder_push_borrowed(
        StarioBrotliDecoder* decoder,
        const unsigned char* data,
        size_t in_len,
        const unsigned char** out,
        size_t* out_len,
    )
    int stario_brotli_decoder_push_bounded(
        StarioBrotliDecoder* decoder,
        const unsigned char* data,
        size_t in_len,
        size_t max_out,
        size_t* consumed,
        const unsigned char** out,
        size_t* out_len,
    )
    int stario_brotli_decoder_finished(const StarioBrotliDecoder* decoder)
    void stario_brotli_decoder_free(StarioBrotliDecoder* decoder)

    ctypedef struct StarioZstdDecoder:
        pass

    StarioZstdDecoder* stario_zstd_decoder_new(int window_log_max)
    int stario_zstd_decoder_push_borrowed(
        StarioZstdDecoder* decoder,
        const unsigned char* data,
        size_t in_len,
        const unsigned char** out,
        size_t* out_len,
    )
    int stario_zstd_decoder_push_bounded(
        StarioZstdDecoder* decoder,
        const unsigned char* data,
        size_t in_len,
        size_t max_out,
        size_t* consumed,
        const unsigned char** out,
        size_t* out_len,
    )
    int stario_zstd_decoder_finished(const StarioZstdDecoder* decoder)
    void stario_zstd_decoder_free(StarioZstdDecoder* decoder)

    const char* STARIO_CODECS_CAPSULE_NAME

    ctypedef struct StarioCodecsAPI:
        size_t struct_size
        StarioBrotli* (*brotli_acquire)(int level, int window_log, int lgblock)
        int (*brotli_block_borrowed)(
            StarioBrotli* brotli,
            const unsigned char* data,
            size_t in_len,
            const unsigned char** out,
            size_t* out_len,
        )
        int (*brotli_finish_borrowed)(
            StarioBrotli* brotli,
            const unsigned char* data,
            size_t in_len,
            const unsigned char** out,
            size_t* out_len,
        )
        void (*brotli_release)(StarioBrotli* brotli)
        int (*brotli_compress_borrowed)(
            int level,
            int window_log,
            const unsigned char* data,
            size_t in_len,
            const unsigned char** out,
            size_t* out_len,
        )
        StarioGzip* (*gzip_acquire)(int level, int window_bits, int mem_level)
        int (*gzip_block_borrowed)(
            StarioGzip* gzip,
            const unsigned char* data,
            size_t in_len,
            const unsigned char** out,
            size_t* out_len,
        )
        int (*gzip_finish_borrowed)(
            StarioGzip* gzip,
            const unsigned char* data,
            size_t in_len,
            const unsigned char** out,
            size_t* out_len,
        )
        void (*gzip_release)(StarioGzip* gzip)
        StarioZstd* (*zstd_acquire)(
            int level, int window_log, int hash_log, int chain_log
        )
        int (*zstd_block_borrowed)(
            StarioZstd* zstd,
            const unsigned char* data,
            size_t in_len,
            const unsigned char** out,
            size_t* out_len,
        )
        int (*zstd_finish_borrowed)(
            StarioZstd* zstd,
            const unsigned char* data,
            size_t in_len,
            const unsigned char** out,
            size_t* out_len,
        )
        void (*zstd_release)(StarioZstd* zstd)

    const StarioCodecsAPI* stario_codecs_api()
