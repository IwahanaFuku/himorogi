"""PMX reader and image decoding, on synthetic data only."""

import random
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "web-viewer" / "py-core"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import image_png  # noqa: E402
import pmx_fixture as fx  # noqa: E402
import pmx_reader as px  # noqa: E402
import pmx_terms_gate as gate  # noqa: E402


class ReaderTest(unittest.TestCase):
    def check(self, source, data):
        model = px.read_pmx(data)
        self.assertEqual(model.trailing_bytes, 0)
        self.assertEqual(len(model.positions), len(source.vertices))
        for got, want in zip(model.positions, source.vertices):
            for a, b in zip(got, want[0]):
                self.assertAlmostEqual(a, b, places=5)
        self.assertEqual(list(model.deform_kinds), [v[3] for v in source.vertices])
        self.assertEqual(list(model.indices), [i for m in source.materials for i in m["faces"]])
        self.assertEqual(model.textures, source.textures)
        self.assertEqual([m.name for m in model.materials], [m["name"] for m in source.materials])
        self.assertEqual([b.name for b in model.bones], [b[0] for b in source.bones])
        for bone, (_, parent, _, extra) in zip(model.bones, source.bones):
            self.assertEqual(bone.parent, -1 if parent is None else source.bone(parent))
            self.assertEqual(bone.grant_parent is not None, "grant" in extra)
            self.assertEqual(bone.fixed_axis is not None, "axis" in extra)
            self.assertEqual(bone.ik is not None, "ik" in extra)
        self.assertEqual([(m.name, m.kind, len(m.offsets)) for m in model.morphs],
                         [(m[0], m[1], len(m[2])) for m in source.morphs])
        self.assertEqual((len(model.rigid_bodies), len(model.joints)), (2, 1))
        self.assertEqual(set(model.sdef), {i for i, v in enumerate(source.vertices) if v[3] == 3})

    def test_every_section_in_every_layout(self):
        for encoding in (0, 1):
            for size in (2, 4):
                source = fx.humanoid(encoding=encoding, index_size=size)
                self.check(source, source.build())

    def test_header_agrees_with_the_terms_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = fx.save(fx.humanoid(comment="規約あり"), tmp)
            self.assertEqual(px.read_pmx(path.read_bytes()).metadata, gate.parse_pmx_metadata(path))

    def test_soft_bodies_are_counted(self):
        data = fx.humanoid().build(2.1) + struct.pack("<i", 1) + b"\0" * 40
        model = px.read_pmx(data)
        self.assertEqual((model.soft_body_count, model.trailing_bytes), (1, 40))

    def test_truncated_files_fail_cleanly(self):
        data = fx.humanoid().build()
        for size in list(range(0, len(data), 97)) + [len(data) - 1]:
            with self.assertRaises(px.PmxParseError):
                px.read_pmx(data[:size])

    def test_damaged_files_never_crash(self):
        data = fx.humanoid().build()
        rng = random.Random(1)
        for _ in range(300):
            broken = bytearray(data)
            for _ in range(3):
                broken[rng.randrange(len(broken))] = rng.randrange(256)
            try:
                px.read_pmx(bytes(broken))
            except px.PmxParseError:
                pass

    def test_errors_name_the_place(self):
        source = fx.humanoid()
        source.bones[0] = ("全ての親", "左足", (0, 0, 0), {})
        with self.assertRaisesRegex(px.PmxParseError, "parent loop"):
            px.read_pmx(source.build())
        source = fx.humanoid()
        source.materials[0]["faces"] = [0, 1, 30000]
        with self.assertRaisesRegex(px.PmxParseError, "faces.*does not exist"):
            px.read_pmx(source.build())
        source = fx.humanoid()
        source.vertices[3] = ([float("nan"), 0, 0], *source.vertices[3][1:])
        with self.assertRaisesRegex(px.PmxParseError, "vertex 3 .*finite"):
            px.read_pmx(source.build())


def decode(data):
    """Minimal decoder for the filter-0 PNG files the converter writes."""
    width, height, depth, color = struct.unpack_from(">IIBB", data, 16)
    assert depth == 8
    channels = {2: 3, 6: 4}[color]
    pos, idat = 8, b""
    while pos < len(data):
        (size,) = struct.unpack_from(">I", data, pos)
        if data[pos + 4 : pos + 8] == b"IDAT":
            idat += data[pos + 8 : pos + 8 + size]
        pos += 12 + size
    raw = zlib.decompress(idat)
    stride = width * channels + 1
    return [
        [tuple(raw[y * stride + 1 + x * channels :][:channels]) for x in range(width)]
        for y in range(height)
    ]


class ImageTest(unittest.TestCase):
    PIXELS = [[(255, 0, 0), (0, 255, 0), (0, 0, 255)], [(255, 255, 255), (255, 0, 0), (0, 0, 0)]]

    def bmp(self, bits, body, palette=b"", compression=0, header=40, masks=b"", height=2):
        offset = 14 + header + len(masks) + len(palette)
        colors = len(palette) // 4
        info = struct.pack("<IiiHHIIiiII", header, 3, height, 1, bits, compression, 0, 0, 0, colors, 0)
        return b"BM" + struct.pack("<IHHI", 0, 0, 0, offset) + info + masks + palette + body

    def test_bmp(self):
        palette = b"".join(bytes((b, g, r, 0)) for r, g, b in
                           [(255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 255), (0, 0, 0)])
        cases = {
            "24": fx.bmp24(3, 2, self.PIXELS),
            "8": self.bmp(8, bytes([3, 0, 4, 0, 0, 1, 2, 0]), palette),
            "4": self.bmp(4, bytes([0x30, 0x40, 0, 0, 0x01, 0x20, 0, 0]), palette),
            "rle8": self.bmp(8, bytes([1, 3, 1, 0, 1, 4, 0, 0, 0, 3, 0, 1, 2, 0, 0, 1]), palette, 1),
            "top-down 32": self.bmp(
                32, b"".join(bytes((b, g, r, 0)) for row in self.PIXELS for r, g, b in row), height=-2),
            "565": self.bmp(16, struct.pack("<8H", 0xFFFF, 0xF800, 0, 0, 0xF800, 0x07E0, 0x001F, 0),
                            compression=3, masks=struct.pack("<3I", 0xF800, 0x07E0, 0x001F)),
        }
        for name, data in cases.items():
            with self.subTest(name):
                self.assertEqual(image_png.sniff(data), "bmp")
                self.assertEqual(decode(image_png.to_png(data, "bmp")), self.PIXELS)

    def test_tga(self):
        def header(kind, bits, descriptor, map_len=0):
            return struct.pack("<BBBHHBHHHHBB", 0, map_len > 0, kind, 0, map_len, 24 if map_len else 0,
                               0, 0, 3, 2, bits, descriptor)

        def bgr(rows):
            return b"".join(bytes((b, g, r)) for row in rows for r, g, b in row)

        palette = bgr([[(255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 255), (0, 0, 0)]])
        rle = b"\x02" + bgr(self.PIXELS[:1]) + b"\x80" + b"\xff" * 3 + b"\x01" + bgr([self.PIXELS[1][1:]])
        cases = {
            "bottom-up": header(2, 24, 0) + bgr(self.PIXELS[::-1]),
            "top-down": header(2, 24, 0x20) + bgr(self.PIXELS),
            "rle": header(10, 24, 0x20) + rle,
            "palette": header(1, 8, 0x20, 5) + palette + bytes([0, 1, 2, 3, 0, 4]),
            "right to left": header(2, 24, 0x30) + bgr([row[::-1] for row in self.PIXELS]),
        }
        for name, data in cases.items():
            with self.subTest(name):
                self.assertEqual(decode(image_png.to_png(data, image_png.sniff(data, "a.TGA"))), self.PIXELS)
        data = header(2, 32, 0x28) + bytes([1, 2, 3, 128] * 6)
        self.assertEqual(decode(image_png.to_png(data, "tga"))[0][0], (3, 2, 1, 128))

    def test_damaged_images_fail_cleanly(self):
        for data, kind in ((fx.bmp24(3, 2, self.PIXELS), "bmp"),
                           (struct.pack("<BBBHHBHHHHBB", 0, 0, 10, 0, 0, 0, 0, 0, 3, 2, 24, 0) + b"\x82", "tga")):
            for size in range(len(data)):
                with self.assertRaises(image_png.ImageError):
                    image_png.to_png(data[:size], kind)

    def test_png_alpha_matches_the_pixels_for_every_filter(self):
        rng = random.Random(2)
        for solid in (False, True):
            rows = [bytes(rng.randrange(256) if not solid or i % 4 < 3 else 255 for i in range(28)) for _ in range(12)]
            got = image_png.png_alpha(fx.png(7, 12, rows, filters=[4, 1, 2, 3, 0]))
            if solid:
                self.assertIsNone(got)
            else:
                self.assertEqual(got, (7, 12, [row[3::4] for row in rows]))
        clear_then_solid = [bytes([9, 9, 9, 0] * 5)] * 3 + [bytes([9, 9, 9, 255] * 5)] * 3
        for kind in range(5):
            got = image_png.png_alpha(fx.png(5, 6, clear_then_solid, filters=[kind]))
            self.assertEqual(got[2], [row[3::4] for row in clear_then_solid])
        body = b"\0\x80"
        chunk = struct.pack(">I", 2) + b"tRNS" + body + struct.pack(">I", zlib.crc32(b"tRNS" + body))
        got = image_png.png_alpha(fx.png(3, 1, [bytes([0, 1, 2])], color=3, extra=chunk))
        self.assertEqual(got[2], [bytes([0, 128, 255])])
        self.assertIsNone(image_png.png_alpha(fx.png(1, 1, [b"abc"], color=2)))


if __name__ == "__main__":
    unittest.main()
