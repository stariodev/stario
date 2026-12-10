"""Cython xxHash64 (seed 0), in `stario_cython.codecs`.

`VECTORS` come from the reference ``xxhash`` package. `RELEASED` were
recorded from stario 5.9.0's own `stario_cython.xxh64` (the PyPI wheel):
asset fingerprints are part of cached URLs, so they must never change.
"""

import random

import pytest

from stario_cython.codecs import xxh64

VECTORS = [
    (b"", "ef46db3751d8e999"),
    (b"a", "d24ec4f1a98c6e5b"),
    (b"abc", "44bc2cf5ad770999"),
    (b"x" * 7, "57abb58a45ee501a"),
    (b"x" * 8, "f3844dcda4eeabbf"),
    (b"x" * 15, "093f6c0ea54b9e89"),
    (b"x" * 16, "0572ac5bed1c5a11"),
    (b"x" * 31, "60dd0d01083b99f0"),
    (b"x" * 32, "e2df261fc2ec30eb"),
    (b"x" * 33, "b3fa465f554208a6"),
    (b"x" * 64, "a97161d5402f516e"),
    (bytes(range(256)), "1facbe8406cd904b"),
    (b"stario asset fingerprint test vector" * 40, "1fdc2f140678d4c7"),
]


@pytest.mark.parametrize(("data", "want"), VECTORS)
def test_xxh64_vectors(data: bytes, want: str) -> None:
    assert xxh64(data).hexdigest() == want
    assert xxh64(data).intdigest() == int(want, 16)
    assert xxh64(data).digest() == int(want, 16).to_bytes(8, "big")


def test_xxh64_update_splits() -> None:
    data = bytes(range(256)) * 9
    want = xxh64(data).hexdigest()
    for step in (1, 3, 7, 31, 32, 33, 63, 1024):
        hasher = xxh64()
        for i in range(0, len(data), step):
            assert hasher.update(data[i : i + step]) is hasher
        assert hasher.hexdigest() == want


def test_xxh64_accepts_buffer_types() -> None:
    want = xxh64(b"abcd").hexdigest()
    assert xxh64(bytearray(b"abcd")).hexdigest() == want
    assert xxh64(memoryview(b"abcd")).hexdigest() == want


def test_xxh64_update_needs_contiguous_bytes() -> None:
    """A strided view is refused rather than hashed as if it were contiguous."""
    data = bytes(range(64))
    assert xxh64(memoryview(data)).hexdigest() == xxh64(data).hexdigest()
    assert xxh64(bytearray(data)).hexdigest() == xxh64(data).hexdigest()
    with pytest.raises((ValueError, BufferError)):
        xxh64(memoryview(data)[::2])
    with pytest.raises((ValueError, BufferError)):
        xxh64(memoryview(data)[::-1])


def _released_corpus() -> dict[str, bytes]:
    corpus = {
        "empty": b"",
        "one": b"\x5a",
        "b31": bytes(range(31)),
        "b32": bytes(range(32)),
        "b33": bytes(range(33)),
        "mib": bytes(i * 131 % 251 for i in range(1 << 20)),
    }
    for seed in (1, 2, 3, 59):
        rng = random.Random(seed)
        corpus[f"rand{seed}"] = rng.randbytes(rng.randrange(1, 5000))
    return corpus


# name: (length, hexdigest) from stario 5.9.0.
RELEASED = {
    "empty": (0, "ef46db3751d8e999"),
    "one": (1, "f146d7bf5f35570b"),
    "b31": (31, "c346d2b59b4d8ee1"),
    "b32": (32, "cbf59c5116ff32b4"),
    "b33": (33, "0c535d1acafb8ead"),
    "mib": (1048576, "b1c0afc23894bf7b"),
    "rand1": (1101, "35aff5c6b1661ce3"),
    "rand2": (464, "93ec1525325c15b8"),
    "rand3": (1950, "3b6d3fb42a6699ba"),
    "rand59": (1837, "5b405231bade74e1"),
}


def test_xxh64_digests_match_stario_5_9() -> None:
    """Every output form, whole and fed in pieces, as 5.9.0 computed it."""
    corpus = _released_corpus()
    assert corpus.keys() == RELEASED.keys()
    for name, data in corpus.items():
        size, want = RELEASED[name]
        assert len(data) == size, name
        whole = xxh64(data)
        assert whole.hexdigest() == want, name
        assert whole.intdigest() == int(want, 16), name
        assert whole.digest() == bytes.fromhex(want), name
        assert xxh64(bytearray(data)).hexdigest() == want, name
        assert xxh64(memoryview(data)).hexdigest() == want, name
        pieces = xxh64()
        for i in range(0, len(data), 4093):
            pieces.update(data[i : i + 4093])
        assert pieces.hexdigest() == want, name


def test_xxh64_takes_what_a_byte_memoryview_took() -> None:
    """The buffer checks of the former `const unsigned char[::1]` argument."""
    import array

    data = bytes(range(64))
    want = xxh64(data).hexdigest()
    assert xxh64(memoryview(data).cast("c")).hexdigest() == want
    assert xxh64(array.array("B", data)).hexdigest() == want
    empty = xxh64(b"").hexdigest()
    assert xxh64().update(None).hexdigest() == empty  # type: ignore[arg-type]
    with pytest.raises(ValueError, match=r"dtype mismatch.*'signed char'"):
        xxh64(memoryview(data).cast("b"))
    with pytest.raises(ValueError, match=r"dtype mismatch.*'int'"):
        xxh64(array.array("i", range(4)))
    with pytest.raises(ValueError, match="wrong number of dimensions"):
        xxh64(memoryview(data).cast("B", (8, 8)))
    with pytest.raises(TypeError):
        xxh64("text")  # type: ignore[arg-type]
