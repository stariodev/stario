"""Content decoding is exact and bounded whatever the split of its input.

A seeded random loop: bodies are compressed (gzip in several members, zstd
in several frames), split at random points and decoded step by step. The
output must equal the original, no piece may pass 64 KiB, and the steps are
bounded by the output size. Mutated inputs must give the same outcome (the
same bytes, or an error) on every split.
"""

from __future__ import annotations

import gzip
import random
import zlib

import pytest

from stario.http.client._errors import ProtocolError
from stario.http.client._models import DECODE_PIECE, _Decoder
from stario_cython.codecs import brotli_compress, zstd_compress

ENCODINGS = ("gzip", "deflate", "br", "zstd")


def body_of(rng: random.Random) -> bytes:
    kind = rng.randrange(4)
    size = rng.choice(
        (0, 1, 7, 100, 4096, DECODE_PIECE, DECODE_PIECE + 1, 3 * DECODE_PIECE)
    )
    size = rng.randrange(size + 1) if rng.random() < 0.3 else size
    if kind == 0:
        return bytes(size)
    if kind == 1:
        return rng.randbytes(size)
    if kind == 2:
        return (b"stario " * (size // 7 + 1))[:size]
    return bytes(rng.randrange(4) for _ in range(min(size, 5000)))


def compress(encoding: str, parts: list[bytes]) -> bytes:
    if encoding == "gzip":
        return b"".join(gzip.compress(p, compresslevel=1) for p in parts)
    if encoding == "zstd":
        return b"".join(zstd_compress(p) for p in parts)
    whole = b"".join(parts)
    if encoding == "deflate":
        return zlib.compress(whole, 1)
    return brotli_compress(whole, 1)


def split(rng: random.Random, data: bytes, mode: str) -> list[bytes]:
    if mode == "whole" or not data:
        return [data]
    if mode == "bytes":
        return [data[i : i + 1] for i in range(len(data))]
    if mode == "small":
        pieces, at = [], 0
        while at < len(data):
            step = rng.randrange(1, 98)
            pieces.append(data[at : at + step])
            at += step
        return pieces
    cuts = sorted(
        rng.sample(range(1, len(data)), min(len(data) - 1, rng.randrange(1, 8)))
    )
    return [data[a:b] for a, b in zip([0, *cuts], [*cuts, len(data)], strict=True)]


def decode(encoding: str, pieces: list[bytes]) -> tuple[bytes | None, int]:
    """Decode like Response does; (output or None on error, steps taken)."""
    decoder = _Decoder(encoding)
    out = bytearray()
    steps = 0
    try:
        for piece in pieces:
            if not piece:
                continue
            decoder.push(piece)
            while decoder.has_work:
                step = decoder.step()
                steps += 1
                assert len(step) <= DECODE_PIECE
                out += step
                assert len(out) <= 64 * 1024 * 1024, "decoding ran away"
        decoder.end()
    except ProtocolError:
        return None, steps
    return bytes(out), steps


@pytest.mark.parametrize("encoding", ENCODINGS)
def test_random_bodies_decode_exactly_on_every_split(encoding: str) -> None:
    rng = random.Random(f"stario-decode-{encoding}")
    for _ in range(600):
        parts = [body_of(rng) for _ in range(rng.choice((1, 1, 2, 3, 7)))]
        original = b"".join(parts)
        data = compress(encoding, parts)
        mode = rng.choice(
            ("whole", "random", "small" if len(data) < 20_000 else "random")
        )
        got, steps = decode(encoding, split(rng, data, mode))
        assert got == original, (encoding, len(original), mode)
        # A step yields a full piece, or empties the input it was handed.
        assert steps <= 2 * (len(original) // DECODE_PIECE) + 2 * len(data) + 4


@pytest.mark.parametrize("encoding", ENCODINGS)
def test_mutated_bodies_give_one_outcome_on_every_split(encoding: str) -> None:
    rng = random.Random(f"stario-mutate-{encoding}")
    for _ in range(400):
        parts = [body_of(rng) for _ in range(rng.choice((1, 2)))]
        data = bytearray(compress(encoding, parts))
        if not data:
            continue
        at = rng.randrange(len(data))
        data[at] ^= 1 << rng.randrange(8)
        mutated = bytes(data)
        if rng.random() < 0.3:
            mutated = mutated[: rng.randrange(len(mutated) + 1)]
        fine = "bytes" if len(mutated) < 2000 else "small"
        outcomes = {
            mode: decode(encoding, split(rng, mutated, mode))[0]
            for mode in ("whole", "random", fine)
        }
        assert len(set(outcomes.values())) == 1, (encoding, at, outcomes.keys())


def test_gzip_members_larger_than_a_step_and_on_its_boundary() -> None:
    sizes = [
        102_400,
        4,
        DECODE_PIECE,
        DECODE_PIECE * 2,
        1,
        300_000,
        0,
        DECODE_PIECE - 1,
    ]
    members = [bytes([i % 251]) * size for i, size in enumerate(sizes)]
    data = b"".join(gzip.compress(m) for m in members)
    rng = random.Random(7)
    for mode in ("whole", "random", "random", "random"):
        got, _ = decode("gzip", split(rng, data, mode))
        assert got == gzip.decompress(data)
    many = b"".join(gzip.compress(b"%d," % i) for i in range(2000))
    assert decode("gzip", split(rng, many, "random"))[0] == gzip.decompress(many)


def test_a_zstd_frame_with_a_wrong_size_fails_on_every_split() -> None:
    empty = bytes.fromhex("28b52ffd2000010000")
    assert decode("zstd", [empty])[0] == b""
    wrong = bytes.fromhex("28b52ffd2001010000")
    rng = random.Random(3)
    for mode in ("whole", "random", "bytes"):
        assert decode("zstd", split(rng, wrong, mode))[0] is None, mode
    cut = zstd_compress(b"hello world" * 100)[:-3]
    for mode in ("whole", "random", "bytes"):
        assert decode("zstd", split(rng, cut, mode))[0] is None, mode
