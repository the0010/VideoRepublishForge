"""The QR encoder is checked by decoding its own output with an independent reader.

No QR library exists in the venv, so the test unmasks the matrix, reads the data
modules back in the specification's zig-zag order, checks every Reed-Solomon block
(all syndromes zero) and recovers the original bytes.
"""

from __future__ import annotations

import pytest

from subforge_app import qr_matrix
from subforge_app.qr_matrix import encode_text


def _gf_tables():
    exp = [0] * 512
    log = [0] * 256
    value = 1
    for index in range(255):
        exp[index] = value
        log[value] = index
        value <<= 1
        if value & 0x100:
            value ^= 0x11D
    for index in range(255, 512):
        exp[index] = exp[index - 255]
    return exp, log


EXP, LOG = _gf_tables()


def _syndromes_zero(block: list[int], ecc_len: int) -> bool:
    for power in range(ecc_len):
        total = 0
        for coefficient in block:
            total = (EXP[(LOG[total] + power) % 255] if total else 0) ^ coefficient
        if total:
            return False
    return True


def _decode(matrix, level: str) -> bytes:
    size, version = matrix.size, matrix.version
    modules = [[matrix.dark(x, y) for x in range(size)] for y in range(size)]
    # format information (first copy): read, unmask, check BCH, extract level and mask
    bits = 0
    positions = [(8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8), (7, 8),
                 (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8)]
    for index, (x, y) in enumerate(positions):
        bits |= int(modules[y][x]) << index
    bits ^= 0x5412
    data = bits >> 10
    # recompute BCH independently
    rem = data
    for _ in range(10):
        rem = (rem << 1) ^ ((rem >> 9) * 0x537)
    assert (data << 10 | rem) == bits, "format information is corrupt"
    assert data >> 3 == {"L": 1, "M": 0}[level]
    mask = data & 7

    builder = qr_matrix._Builder(version, level)
    function = builder.function

    def inverted(x, y):
        return [
            (x + y) % 2 == 0, y % 2 == 0, x % 3 == 0, (x + y) % 3 == 0,
            (x // 3 + y // 2) % 2 == 0, x * y % 2 + x * y % 3 == 0,
            (x * y % 2 + x * y % 3) % 2 == 0, ((x + y) % 2 + x * y % 3) % 2 == 0,
        ][mask]

    stream: list[int] = []
    for right in range(size - 1, 0, -2):
        if right <= 6:
            right -= 1
        for vertical in range(size):
            for offset in range(2):
                x = right - offset
                upward = ((right + 1) & 2) == 0
                y = size - 1 - vertical if upward else vertical
                if not function[y][x]:
                    stream.append(int(modules[y][x] ^ inverted(x, y)))
    codewords = [int("".join(map(str, stream[index:index + 8])), 2)
                 for index in range(0, len(stream) // 8 * 8, 8)]

    blocks_count = qr_matrix._BLOCKS[level][version]
    ecc_len = qr_matrix._ECC_PER_BLOCK[level][version]
    raw = qr_matrix._raw_modules(version) // 8
    assert len(codewords) == raw
    short_blocks = blocks_count - raw % blocks_count
    short_len = raw // blocks_count
    lengths = [short_len + (0 if index < short_blocks else 1) for index in range(blocks_count)]
    blocks: list[list[int]] = [[] for _ in range(blocks_count)]
    cursor = 0
    # De-interleave: data columns first (blocks differ in length), then ecc columns.
    data_lengths = [length - ecc_len for length in lengths]
    for position in range(max(data_lengths)):
        for index in range(blocks_count):
            if position < data_lengths[index]:
                blocks[index].append(codewords[cursor])
                cursor += 1
    for _ in range(ecc_len):
        for index in range(blocks_count):
            blocks[index].append(codewords[cursor])
            cursor += 1
    assert cursor == len(codewords)
    assert all(_syndromes_zero(block, ecc_len) for block in blocks), "Reed-Solomon check failed"

    payload_bits: list[int] = []
    for index, block in enumerate(blocks):
        for byte in block[:data_lengths[index]]:
            payload_bits.extend((byte >> shift) & 1 for shift in range(7, -1, -1))
    assert payload_bits[:4] == [0, 1, 0, 0]
    count_bits = 8 if version < 10 else 16
    length = int("".join(map(str, payload_bits[4:4 + count_bits])), 2)
    start = 4 + count_bits
    data_bytes = bytes(int("".join(map(str, payload_bits[start + 8 * index:start + 8 * index + 8])), 2)
                       for index in range(length))
    return data_bytes


@pytest.mark.parametrize("level", ["L", "M"])
@pytest.mark.parametrize("text", [
    "A",
    "https://passport.bilibili.com/x/passport-tv-login/h5/qrcode/auth?auth_code=0123456789abcdef0123456789abcdef",
    "https://example.test/中文/路径?x=" + "y" * 120,
    "z" * 200,
])
def test_matrix_decodes_back_to_the_original_text(text, level):
    matrix = encode_text(text, level)
    assert len(matrix.rows) == matrix.size == matrix.version * 4 + 17
    assert all(len(row) == matrix.size for row in matrix.rows)
    assert _decode(matrix, level) == text.encode("utf-8")


def test_finder_patterns_and_timing_are_in_place():
    matrix = encode_text("hello")
    size = matrix.size
    for ox, oy in ((0, 0), (size - 7, 0), (0, size - 7)):
        for dy in range(7):
            for dx in range(7):
                ring = max(abs(dx - 3), abs(dy - 3))
                assert matrix.dark(ox + dx, oy + dy) == (ring != 2)
    for index in range(8, size - 8):
        assert matrix.dark(index, 6) == (index % 2 == 0)


def test_oversized_or_empty_input_is_rejected():
    with pytest.raises(ValueError):
        encode_text("")
    with pytest.raises(ValueError):
        encode_text("x" * 400)
    with pytest.raises(ValueError):
        encode_text("x", "H")
