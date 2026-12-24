"""Model texture decoding without third-party packages (standard library only).

PNG and JPEG are valid glTF images and pass through untouched. BMP and TGA are
rewritten as PNG. Anything else (DDS, GIF, ...) is reported as unsupported.
``png_alpha`` reads just the alpha channel, to choose a glTF alpha mode.
"""

from __future__ import annotations

import struct
import zlib
from itertools import accumulate

MAX_PIXELS = 16384 * 16384


class ImageError(ValueError):
    """Raised when an image is damaged or uses an unsupported format."""


def sniff(data: bytes, name: str = "") -> str:
    """Return the real format of the data; the file extension is only used for TGA."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data.startswith(b"BM"):
        return "bmp"
    if data.startswith(b"DDS "):
        return "dds"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if name.lower().endswith(".tga"):
        return "tga"
    return "unknown"


def to_png(data: bytes, kind: str) -> bytes:
    """Convert BMP or TGA data to PNG."""
    decode = {"bmp": _decode_bmp, "tga": _decode_tga}.get(kind)
    if decode is None:
        raise ImageError(f"unsupported image format: {kind}")
    try:
        width, height, channels, rows = decode(data)
    except (struct.error, IndexError) as exc:
        raise ImageError(f"damaged {kind} image: {exc}") from exc
    return write_png(width, height, channels, rows)


def write_png(width: int, height: int, channels: int, rows: list[bytes]) -> bytes:
    def chunk(tag: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body))

    head = struct.pack(">IIBBBBB", width, height, 8, 6 if channels == 4 else 2, 0, 0, 0)
    raw = b"".join(b"\0" + row for row in rows)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", head)
        + chunk(b"IDAT", zlib.compress(raw, 6))
        + chunk(b"IEND", b"")
    )


def _check_size(width: int, height: int) -> None:
    if width <= 0 or height <= 0 or width * height > MAX_PIXELS:
        raise ImageError(f"invalid image size {width}x{height}")


def _swap_bgr(rows: list[bytes], channels: int) -> list[bytes]:
    out = []
    for row in rows:
        new = bytearray(row)
        new[0::channels] = row[2::channels]
        new[2::channels] = row[0::channels]
        out.append(bytes(new))
    return out


def _drop_unused_alpha(rows: list[bytes]) -> tuple[int, list[bytes]]:
    """RGBA rows whose alpha is zero everywhere never meant "invisible": make them RGB."""
    if any(any(row[3::4]) for row in rows):
        return 4, rows
    out = []
    for row in rows:
        new = bytearray(len(row) // 4 * 3)
        for lane in range(3):
            new[lane::3] = row[lane::4]
        out.append(bytes(new))
    return 3, out


def _expand_masks(values, masks: tuple[int, ...]) -> bytes:
    """Turn packed pixels into 8-bit channels, one per bit mask."""
    shifts = [(mask & -mask).bit_length() - 1 if mask else 0 for mask in masks]
    tops = [mask >> shift for mask, shift in zip(masks, shifts)]
    lanes = list(zip(masks, shifts, tops))
    cache: dict[int, bytes] = {}
    out = []
    for value in values:
        pixel = cache.get(value)
        if pixel is None:
            pixel = cache[value] = bytes(
                (((value & m) >> s) * 255 + t // 2) // t if t else 0 for m, s, t in lanes
            )
        out.append(pixel)
    return b"".join(out)


def _unpack_indices(row: bytes, bits: int, width: int) -> bytes:
    if bits == 8:
        return row[:width]
    per_byte, mask = 8 // bits, (1 << bits) - 1
    out = bytearray()
    for byte in row:
        for i in range(per_byte):
            out.append(byte >> (8 - bits * (i + 1)) & mask)
    return bytes(out[:width])


def _look_up(row: bytes, palette: list[bytes]) -> bytes:
    try:
        return b"".join([palette[i] for i in row])
    except IndexError as exc:
        raise ImageError("a pixel uses a colour outside the palette") from exc


def _bmp_rle(data: bytes, pos: int, width: int, height: int, four_bit: bool) -> list[bytes]:
    rows = [bytearray(width) for _ in range(height)]
    x = y = 0

    def put(value: int) -> None:
        nonlocal x
        if x < width and y < height:
            rows[y][x] = value
        x += 1

    while y < height:
        count, value = data[pos], data[pos + 1]
        pos += 2
        if count:
            for i in range(count):
                put((value >> 4 if i % 2 == 0 else value & 15) if four_bit else value)
        elif value == 0:
            x, y = 0, y + 1
        elif value == 1:
            break
        elif value == 2:
            x, y = x + data[pos], y + data[pos + 1]
            pos += 2
        else:
            size = (value + 1) // 2 if four_bit else value
            run = data[pos : pos + size]
            if len(run) < size:
                raise ImageError("bmp image data ends early")
            for i in range(value):
                put((run[i // 2] >> 4 if i % 2 == 0 else run[i // 2] & 15) if four_bit else run[i])
            pos += size + size % 2
    return [bytes(row) for row in rows]


def _decode_bmp(data: bytes) -> tuple[int, int, int, list[bytes]]:
    (offset, header) = struct.unpack_from("<II", data, 10)
    masks = None
    colors = compression = 0
    if header == 12:
        width, height, _, bits = struct.unpack_from("<HHHH", data, 18)
        entry = 3
    elif header >= 40:
        width, height, _, bits, compression = struct.unpack_from("<iiHHI", data, 18)
        (colors,) = struct.unpack_from("<I", data, 46)
        entry = 4
        if compression in (3, 6):
            masks = struct.unpack_from("<4I", data, 54)
            if header < 56 and compression == 3:
                masks = masks[:3] + (0,)
    else:
        raise ImageError(f"unsupported bmp header size {header}")
    bottom_up, height = height > 0, abs(height)
    _check_size(width, height)
    if compression not in (0, 1, 2, 3, 6):
        raise ImageError(f"unsupported bmp compression {compression}")

    channels = 3
    if bits <= 8:
        if bits not in (1, 4, 8):
            raise ImageError(f"unsupported bmp bit depth {bits}")
        start = 14 + header
        count = min(colors or 1 << bits, 1 << bits, (len(data) - start) // entry)
        palette = [
            bytes((data[p + 2], data[p + 1], data[p]))
            for p in range(start, start + count * entry, entry)
        ]
    if compression in (1, 2):
        rows = _bmp_rle(data, offset, width, height, compression == 2)
        rows = [_look_up(row, palette) for row in rows]
    else:
        stride = (width * bits + 31) // 32 * 4
        if offset + stride * height > len(data):
            raise ImageError("bmp image data ends early")
        rows = [data[offset + y * stride : offset + (y + 1) * stride] for y in range(height)]
        if bits <= 8:
            rows = [_look_up(_unpack_indices(row, bits, width), palette) for row in rows]
        elif bits == 24:
            rows = _swap_bgr([row[: width * 3] for row in rows], 3)
        elif bits == 32 and (masks is None or masks[:3] == (0xFF0000, 0xFF00, 0xFF)):
            channels, rows = _drop_unused_alpha(_swap_bgr(rows, 4))
        elif bits in (16, 32):
            if masks is None:
                masks = (0x7C00, 0x3E0, 0x1F, 0)
            used = masks if masks[3] else masks[:3]
            code = "H" if bits == 16 else "I"
            fmt = f"<{width}{code}"
            rows = [_expand_masks(struct.unpack_from(fmt, row), used) for row in rows]
            if len(used) == 4:
                channels, rows = _drop_unused_alpha(rows)
        else:
            raise ImageError(f"unsupported bmp bit depth {bits}")
    if bottom_up:
        rows.reverse()
    return width, height, channels, rows


def _decode_tga(data: bytes) -> tuple[int, int, int, list[bytes]]:
    id_len, has_map, kind = data[0], data[1], data[2]
    map_first, map_len, map_bits = struct.unpack_from("<HHB", data, 3)
    width, height, bits, descriptor = struct.unpack_from("<HHBB", data, 12)
    _check_size(width, height)
    base = kind & 7
    if kind not in (1, 2, 3, 9, 10, 11) or (base == 1 and (not has_map or bits != 8)):
        raise ImageError(f"unsupported tga type {kind} ({bits} bits)")
    if base != 1 and bits not in ((8,) if base == 3 else (15, 16, 24, 32)):
        raise ImageError(f"unsupported tga bit depth {bits}")
    size = (bits + 7) // 8
    pos = 18 + id_len
    map_size = (map_bits + 7) // 8
    color_map = data[pos : pos + map_len * map_size] if has_map else b""
    pos += map_len * map_size if has_map else 0

    total = width * height * size
    if kind < 8:
        raw = data[pos : pos + total]
    else:
        parts, length = [], 0
        while length < total:
            packet = data[pos]
            count = (packet & 127) + 1
            if packet & 128:
                part = data[pos + 1 : pos + 1 + size] * count
                pos += 1 + size
            else:
                part = data[pos + 1 : pos + 1 + size * count]
                pos += 1 + size * count
            if len(part) != size * count:
                break
            parts.append(part)
            length += len(part)
        raw = b"".join(parts)[:total]
    if len(raw) < total:
        raise ImageError("tga image data ends early")

    channels = 3
    stride = width * size
    rows = [raw[y * stride : (y + 1) * stride] for y in range(height)]
    if base == 3:
        gray = [bytes((i, i, i)) for i in range(256)]
        rows = [_look_up(row, gray) for row in rows]
    elif base == 1:
        colors = _tga_pixels([color_map], map_bits)
        channels, flat = colors[0], colors[1][0]
        palette = [b""] * map_first + [
            flat[i : i + channels] for i in range(0, len(flat), channels)
        ]
        rows = [_look_up(row, palette) for row in rows]
        if any(len(row) != width * channels for row in rows):
            raise ImageError("a pixel uses a colour outside the palette")
    else:
        channels, rows = _tga_pixels(rows, bits)
    if descriptor & 0x10:  # stored right to left
        rows = [
            b"".join(row[i : i + channels] for i in range(len(row) - channels, -1, -channels))
            for row in rows
        ]
    if not descriptor & 0x20:  # stored bottom to top
        rows.reverse()
    return width, height, channels, rows


def _tga_pixels(rows: list[bytes], bits: int) -> tuple[int, list[bytes]]:
    if bits == 24:
        return 3, _swap_bgr(rows, 3)
    if bits == 32:
        return _drop_unused_alpha(_swap_bgr(rows, 4))
    if bits in (15, 16):
        masks = (0x7C00, 0x3E0, 0x1F)
        return 3, [
            _expand_masks(struct.unpack(f"<{len(row) // 2}H", row), masks) for row in rows
        ]
    raise ImageError(f"unsupported tga bit depth {bits}")


def _png_parts(data: bytes):
    """Return (width, height, depth, colour type, interlace, tRNS, PLTE, compressed data)."""
    width = height = 0
    depth = color = interlace = 0
    transparency = None
    palette = b""
    idat = []
    pos = 8
    while pos + 8 <= len(data):
        (length,) = struct.unpack_from(">I", data, pos)
        tag, body = data[pos + 4 : pos + 8], data[pos + 8 : pos + 8 + length]
        if len(body) < length:
            raise ImageError("png file ends early")
        pos += 12 + length
        if tag == b"IHDR":
            if length != 13:
                raise ImageError("png header is damaged")
            width, height, depth, color, _, _, interlace = struct.unpack(">IIBBBBB", body)
            _check_size(width, height)
        elif tag == b"PLTE":
            palette = body
        elif tag == b"tRNS":
            transparency = body
        elif tag == b"IDAT":
            idat.append(body)
        elif tag == b"IEND":
            break
    if not width or not idat:
        raise ImageError("png file has no image data")
    return width, height, depth, color, interlace, transparency, palette, b"".join(idat)


def png_alpha(data: bytes) -> tuple[int, int, list[bytes]] | None:
    """Return (width, height, alpha rows), or None if every pixel is opaque.

    PNG filters work on each byte lane independently, so only the alpha lane is
    decoded. Raises ``ImageError`` for layouts it cannot read (interlaced
    images, colour-key transparency, damaged data).
    """
    width, height, depth, color, interlace, transparency, _, idat = _png_parts(data)
    if color not in (4, 6):
        if transparency is None or (color == 3 and min(transparency, default=255) == 255):
            return None
        if color != 3:
            raise ImageError("png uses colour-key transparency")
    if interlace:
        raise ImageError("png is interlaced")

    lanes = {3: 1, 4: 2, 6: 4}[color]
    step = lanes * depth // 8 if depth >= 8 else 1
    first = 0 if color == 3 else step - depth // 8  # high byte of the alpha sample
    stride = (width * lanes * depth + 7) // 8
    try:
        raw = zlib.decompress(idat)
    except zlib.error as exc:
        raise ImageError(f"png data is damaged: {exc}") from exc
    if len(raw) < (stride + 1) * height:
        raise ImageError("png image data ends early")

    rows = []
    prev = bytes(len(range(first, stride, step)))
    for y in range(height):
        start = y * (stride + 1)
        prev = _unfilter(raw[start], raw[start + 1 + first : start + 1 + stride : step], prev)
        rows.append(prev)
    if color == 3:
        table = bytes(transparency[:256]) + b"\xff" * (256 - len(transparency))
        rows = [_unpack_indices(row, depth, width).translate(table) for row in rows]
    if all(row.count(255) == len(row) for row in rows):
        return None
    return width, height, rows


def read_rgb(data: bytes, kind: str) -> list[bytes]:
    """Decode a small PNG, BMP or TGA image to rows of 8-bit RGB. Alpha is ignored."""
    if kind != "png":
        data = to_png(data, kind)
    width, height, depth, color, interlace, _, palette, packed = _png_parts(data)
    lanes = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(color)
    if lanes is None or interlace:
        raise ImageError("png layout is not supported here")
    stride = (width * lanes * depth + 7) // 8
    step = max(1, lanes * depth // 8)
    try:
        raw = zlib.decompress(packed)
    except zlib.error as exc:
        raise ImageError(f"png data is damaged: {exc}") from exc
    if len(raw) < (stride + 1) * height:
        raise ImageError("png image data ends early")
    table = [palette[i : i + 3] for i in range(0, len(palette) - 2, 3)]
    rows = []
    prev = [bytes(len(range(k, stride, step))) for k in range(step)]
    for y in range(height):
        start = y * (stride + 1)
        line = raw[start + 1 : start + 1 + stride]
        prev = [_unfilter(raw[start], line[k::step], prev[k]) for k in range(step)]
        if color in (2, 6):
            picked = prev[:3] if depth == 8 else prev[0:6:2]
        else:
            lane = prev[0] if depth >= 8 else _unpack_indices(prev[0], depth, width)
            if color == 3:
                rows.append(_look_up(lane, table))
                continue
            if depth < 8:
                lane = bytes([v * 255 // ((1 << depth) - 1) for v in lane])
            picked = [lane] * 3
        rows.append(bytes([c for pixel in zip(*picked) for c in pixel]))
    return rows


def _unfilter(kind: int, row: bytes, prev: bytes) -> bytes:
    if kind == 0:
        return row
    if kind == 1:
        if row.count(0, 1) == len(row) - 1:
            return row[:1] * len(row)
        return bytes([v & 255 for v in accumulate(row)])
    if kind == 2:
        if row.count(0) == len(row):
            return prev
        return bytes([(a + b) & 255 for a, b in zip(row, prev)])
    out = bytearray(len(row))
    left = 0
    if kind == 3:
        for i, (value, up) in enumerate(zip(row, prev)):
            out[i] = left = (value + (left + up >> 1)) & 255
        return bytes(out)
    if kind != 4:
        raise ImageError(f"png uses an unknown filter {kind}")
    if row.count(0, 1) == len(row) - 1 and prev.count(prev[0]) == len(prev):
        return bytes([(row[0] + prev[0]) & 255]) * len(row)
    corner = 0
    for i, (value, up) in enumerate(zip(row, prev)):
        if up == corner:
            best = left
        elif left == corner:
            best = up
        else:
            guess = left + up - corner
            a, b, c = abs(guess - left), abs(guess - up), abs(guess - corner)
            best = left if a <= b and a <= c else up if b <= c else corner
        out[i] = left = (value + best) & 255
        corner = up
    return bytes(out)
