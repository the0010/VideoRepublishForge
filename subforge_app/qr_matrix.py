"""Minimal QR Code encoder (byte mode, versions 1-10, error correction L or M).

The WinUI front end shows the Bilibili login QR code but ships no QR library, and the
project adds no new dependency, so the host computes the module matrix and the front end
only paints it. The algorithm follows the QR Code Model 2 specification (ISO/IEC 18004):
Reed-Solomon over GF(256) with polynomial 0x11D, the eight data masks selected by the
specification's penalty rules, BCH-protected format and version information.

The returned matrix is login-equivalent while the code lives (see
``media_sink.bili.qrcode_login``): callers must not log it.
"""

from __future__ import annotations

from dataclasses import dataclass

MAX_VERSION = 10
#: ``ecc_codewords_per_block[level][version]`` and ``blocks[level][version]`` (index 0 unused).
_ECC_PER_BLOCK = {
    "L": (0, 7, 10, 15, 20, 26, 18, 20, 24, 30, 18),
    "M": (0, 10, 16, 26, 18, 24, 16, 18, 22, 22, 26),
}
_BLOCKS = {
    "L": (0, 1, 1, 1, 1, 1, 2, 2, 2, 2, 4),
    "M": (0, 1, 1, 1, 2, 2, 4, 4, 4, 5, 5),
}
_FORMAT_BITS = {"L": 1, "M": 0}


@dataclass(frozen=True)
class QrMatrix:
    size: int
    version: int
    #: One string of ``"1"`` (dark) / ``"0"`` (light) per row.
    rows: tuple[str, ...]

    def dark(self, x: int, y: int) -> bool:
        return self.rows[y][x] == "1"


def _raw_modules(version: int) -> int:
    result = (16 * version + 128) * version + 64
    if version >= 2:
        count = version // 7 + 2
        result -= (25 * count - 10) * count - 55
        if version >= 7:
            result -= 36
    return result


def _data_codewords(version: int, level: str) -> int:
    return _raw_modules(version) // 8 - _ECC_PER_BLOCK[level][version] * _BLOCKS[level][version]


def alignment_positions(version: int) -> list[int]:
    if version == 1:
        return []
    count = version // 7 + 2
    size = version * 4 + 17
    step = (version * 4 + count * 2 + 1) // (count * 2 - 2) * 2
    positions = [size - 7 - index * step for index in range(count - 1)] + [6]
    return list(reversed(positions))


def _gf_multiply(x: int, y: int) -> int:
    result = 0
    for shift in range(7, -1, -1):
        result = (result << 1) ^ ((result >> 7) * 0x11D)
        result ^= ((y >> shift) & 1) * x
    return result


def _rs_divisor(degree: int) -> list[int]:
    result = [0] * (degree - 1) + [1]
    root = 1
    for _ in range(degree):
        for index in range(degree):
            result[index] = _gf_multiply(result[index], root)
            if index + 1 < degree:
                result[index] ^= result[index + 1]
        root = _gf_multiply(root, 2)
    return result


def rs_remainder(data: list[int], divisor: list[int]) -> list[int]:
    result = [0] * len(divisor)
    for byte in data:
        factor = byte ^ result.pop(0)
        result.append(0)
        for index, coefficient in enumerate(divisor):
            result[index] ^= _gf_multiply(coefficient, factor)
    return result


class _Builder:
    def __init__(self, version: int, level: str) -> None:
        self.version = version
        self.level = level
        self.size = version * 4 + 17
        self.modules = [[False] * self.size for _ in range(self.size)]
        self.function = [[False] * self.size for _ in range(self.size)]
        self._draw_function_patterns()

    # ---- function patterns ---------------------------------------------------------------
    def _set(self, x: int, y: int, dark: bool) -> None:
        self.modules[y][x] = dark
        self.function[y][x] = True

    def _draw_function_patterns(self) -> None:
        for index in range(self.size):
            self._set(6, index, index % 2 == 0)
            self._set(index, 6, index % 2 == 0)
        self._finder(3, 3)
        self._finder(self.size - 4, 3)
        self._finder(3, self.size - 4)
        positions = alignment_positions(self.version)
        count = len(positions)
        for i in range(count):
            for j in range(count):
                if not ((i == 0 and j == 0) or (i == 0 and j == count - 1) or (i == count - 1 and j == 0)):
                    self._alignment(positions[i], positions[j])
        self.draw_format(0)
        self._draw_version()

    def _finder(self, x: int, y: int) -> None:
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                distance = max(abs(dx), abs(dy))
                xx, yy = x + dx, y + dy
                if 0 <= xx < self.size and 0 <= yy < self.size:
                    self._set(xx, yy, distance not in (2, 4))

    def _alignment(self, x: int, y: int) -> None:
        for dy in range(-2, 3):
            for dx in range(-2, 3):
                self._set(x + dx, y + dy, max(abs(dx), abs(dy)) != 1)

    def draw_format(self, mask: int) -> None:
        data = _FORMAT_BITS[self.level] << 3 | mask
        remainder = data
        for _ in range(10):
            remainder = (remainder << 1) ^ ((remainder >> 9) * 0x537)
        bits = (data << 10 | remainder) ^ 0x5412
        bit = lambda index: ((bits >> index) & 1) != 0  # noqa: E731
        for index in range(0, 6):
            self._set(8, index, bit(index))
        self._set(8, 7, bit(6))
        self._set(8, 8, bit(7))
        self._set(7, 8, bit(8))
        for index in range(9, 15):
            self._set(14 - index, 8, bit(index))
        for index in range(0, 8):
            self._set(self.size - 1 - index, 8, bit(index))
        for index in range(8, 15):
            self._set(8, self.size - 15 + index, bit(index))
        self._set(8, self.size - 8, True)

    def _draw_version(self) -> None:
        if self.version < 7:
            return
        remainder = self.version
        for _ in range(12):
            remainder = (remainder << 1) ^ ((remainder >> 11) * 0x1F25)
        bits = self.version << 12 | remainder
        for index in range(18):
            bit = ((bits >> index) & 1) != 0
            a = self.size - 11 + index % 3
            b = index // 3
            self._set(a, b, bit)
            self._set(b, a, bit)

    # ---- data ----------------------------------------------------------------------------
    def draw_codewords(self, data: list[int]) -> None:
        index = 0
        for right in range(self.size - 1, 0, -2):
            if right <= 6:
                right -= 1
            for vertical in range(self.size):
                for offset in range(2):
                    x = right - offset
                    upward = ((right + 1) & 2) == 0
                    y = self.size - 1 - vertical if upward else vertical
                    if not self.function[y][x] and index < len(data) * 8:
                        self.modules[y][x] = ((data[index >> 3] >> (7 - (index & 7))) & 1) != 0
                        index += 1

    def apply_mask(self, mask: int) -> None:
        for y in range(self.size):
            for x in range(self.size):
                if self.function[y][x]:
                    continue
                if mask == 0:
                    invert = (x + y) % 2 == 0
                elif mask == 1:
                    invert = y % 2 == 0
                elif mask == 2:
                    invert = x % 3 == 0
                elif mask == 3:
                    invert = (x + y) % 3 == 0
                elif mask == 4:
                    invert = (x // 3 + y // 2) % 2 == 0
                elif mask == 5:
                    invert = x * y % 2 + x * y % 3 == 0
                elif mask == 6:
                    invert = (x * y % 2 + x * y % 3) % 2 == 0
                else:
                    invert = ((x + y) % 2 + x * y % 3) % 2 == 0
                self.modules[y][x] ^= invert

    def penalty(self) -> int:
        size, modules = self.size, self.modules
        score = 0
        lines = [row for row in modules] + [[modules[y][x] for y in range(size)] for x in range(size)]
        for line in lines:
            run = 1
            for index in range(1, size):
                if line[index] == line[index - 1]:
                    run += 1
                else:
                    if run >= 5:
                        score += 3 + run - 5
                    run = 1
            if run >= 5:
                score += 3 + run - 5
            text = "".join("1" if cell else "0" for cell in line)
            score += 40 * (text.count("10111010000") + text.count("00001011101"))
        for y in range(size - 1):
            for x in range(size - 1):
                if modules[y][x] == modules[y][x + 1] == modules[y + 1][x] == modules[y + 1][x + 1]:
                    score += 3
        dark = sum(cell for row in modules for cell in row)
        total = size * size
        score += ((abs(dark * 20 - total * 10) + total - 1) // total - 1) * 10
        return score


def _interleave(data: list[int], version: int, level: str) -> list[int]:
    blocks_count = _BLOCKS[level][version]
    ecc_len = _ECC_PER_BLOCK[level][version]
    raw = _raw_modules(version) // 8
    short_blocks = blocks_count - raw % blocks_count
    short_len = raw // blocks_count
    divisor = _rs_divisor(ecc_len)
    blocks: list[list[int]] = []
    offset = 0
    for index in range(blocks_count):
        length = short_len - ecc_len + (0 if index < short_blocks else 1)
        chunk = data[offset:offset + length]
        offset += length
        ecc = rs_remainder(chunk, divisor)
        if index < short_blocks:
            chunk = chunk + [0]
        blocks.append(chunk + ecc)
    result: list[int] = []
    for position in range(len(blocks[0])):
        for block_index, block in enumerate(blocks):
            if position != short_len - ecc_len or block_index >= short_blocks:
                result.append(block[position])
    return result


def encode_text(text: str, level: str = "M") -> QrMatrix:
    """Encode ``text`` (UTF-8, byte mode) into a QR module matrix."""
    if level not in _FORMAT_BITS:
        raise ValueError("unsupported error correction level")
    payload = text.encode("utf-8")
    if not payload:
        raise ValueError("nothing to encode")
    version = 0
    for candidate in range(1, MAX_VERSION + 1):
        count_bits = 8 if candidate < 10 else 16
        if 4 + count_bits + len(payload) * 8 <= _data_codewords(candidate, level) * 8:
            version = candidate
            break
    if version == 0:
        raise ValueError("text is too long for the supported QR versions")
    bits: list[int] = []

    def put(value: int, length: int) -> None:
        bits.extend((value >> shift) & 1 for shift in range(length - 1, -1, -1))

    put(0b0100, 4)
    put(len(payload), 8 if version < 10 else 16)
    for byte in payload:
        put(byte, 8)
    capacity = _data_codewords(version, level) * 8
    put(0, min(4, capacity - len(bits)))
    put(0, -len(bits) % 8)
    data = [int("".join(map(str, bits[index:index + 8])), 2) for index in range(0, len(bits), 8)]
    pad = 0xEC
    while len(data) < capacity // 8:
        data.append(pad)
        pad ^= 0xEC ^ 0x11
    codewords = _interleave(data, version, level)
    best_mask, best_score = 0, None
    builder = _Builder(version, level)
    builder.draw_codewords(codewords)
    for mask in range(8):
        builder.apply_mask(mask)
        builder.draw_format(mask)
        score = builder.penalty()
        builder.apply_mask(mask)
        if best_score is None or score < best_score:
            best_mask, best_score = mask, score
    builder.apply_mask(best_mask)
    builder.draw_format(best_mask)
    rows = tuple("".join("1" if cell else "0" for cell in row) for row in builder.modules)
    return QrMatrix(builder.size, version, rows)
