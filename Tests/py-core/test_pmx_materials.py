"""PMX materials as MToon, checked by evaluating the MToon 1.0 formulas here.

Synthetic data only. Run: python -m unittest discover -s Tests/py-core
"""

import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "web-viewer" / "py-core"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import convert_pmx as cp  # noqa: E402
import image_png  # noqa: E402
import pmx_fixture as fx  # noqa: E402


def linear(c):
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def srgb(c):
    return c * 12.92 if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055


def mtoon(material, dot_nl):
    """Colour under a white light of strength 1, as in the MToon specification (sRGB 0-255)."""
    m = material["extensions"]["VRMC_materials_mtoon"]
    soft = 1 - m["shadingToonyFactor"]
    t = min(1, max(0, (dot_nl + m["shadingShiftFactor"] + soft) / (2 * soft)))
    lit, shade = material["pbrMetallicRoughness"]["baseColorFactor"], m["shadeColorFactor"]
    return [255 * srgb(b + (a - b) * t) for a, b in zip(lit, shade)]


def rgb_png(rows, filters=None):
    return fx.png(len(rows[0]) // 3, len(rows), rows, color=2, filters=filters)


class MaterialTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def convert(self, balls, files=None):
        """One smooth ball per dict of material values, after the figure's own three materials."""
        model = fx.humanoid()
        model.textures += list(files or ())
        for i, values in enumerate(balls):
            values = dict(values)
            first = len(model.vertices)
            faces = model.ball((0, 25 + 2 * i, 0), 0.8, "頭", 6)
            scale = values.pop("scale", None)
            if scale:
                for v in range(first, len(model.vertices)):
                    model.edge_scales[v] = scale(model.vertices[v][2])
            model.materials.append({"name": f"ball{i}", "faces": faces, "diffuse": (1, 1, 1, 1),
                                    "ambient": (0.5, 0.5, 0.5), "flags": 0, "toon": (False, -1), **values})
        path = fx.save(model, self.dir / "m")
        for name, data in (files or {}).items():
            (path.parent / name).write_bytes(data)
        self.model = model
        self.gltf, self.data, self.report = cp.convert_pmx(path)
        return self.gltf["materials"][3:]

    def image(self, texture):
        view = self.gltf["bufferViews"][self.gltf["images"][self.gltf["textures"][texture]["source"]]["bufferView"]]
        return self.data[view["byteOffset"] : view["byteOffset"] + view["byteLength"]]

    def test_without_toon_the_light_direction_does_not_matter(self):
        ball, = self.convert([{"diffuse": (0.5, 0.25, 0, 1), "ambient": (0.2, 0.2, 0.2)}])
        for angle in (-1, -0.3, 0.3, 1):
            for got, want in zip(mtoon(ball, angle), (0.2 + 0.5 * 154 / 255, 0.2 + 0.25 * 154 / 255, 0.2)):
                self.assertAlmostEqual(got, 255 * want, delta=0.01)

    def test_shared_toons(self):
        balls = self.convert([{"toon": (True, i)} for i in range(10)])
        dark = [mtoon(b, -0.99) for b in balls]
        for got, want in zip(dark[:4], ([205] * 3, [245, 225, 225], [154] * 3, [248, 239, 235])):
            for a, b in zip(got, want):
                self.assertAlmostEqual(a, b, delta=0.6)
        for ball in balls[:4]:
            self.assertEqual([round(c) for c in mtoon(ball, 0.05)], [255] * 3)
            self.assertLess(min(mtoon(ball, -0.05)), 250)
        for ball in balls[6:]:
            self.assertEqual([round(c) for c in mtoon(ball, -1)], [255] * 3)

    def test_toon_files(self):
        def ramp(y):  # soft border, darkest rows at the bottom
            t = min(1, max(0, (y - 10) / 12))
            return [255 - round(k * t) for k in (10, 90, 140)]

        rows = [bytes(ramp(y) * 32) for y in range(32)]
        balls = self.convert(
            [{"toon": (False, 4)}, {"toon": (False, 5)}, {"toon": (False, 6)}],
            {"soft.png": rgb_png(rows, [0, 1, 2, 3, 4]), "none.png": b"", "same.bmp": fx.bmp24(4, 32, [[tuple(ramp(y))] * 4 for y in range(32)])})
        # MToon blends in linear space, so a ramp made in sRGB cannot match everywhere.
        for y in range(32):
            for a, b in zip(mtoon(balls[0], 1 - (2 * y + 1) / 32), ramp(y)):
                self.assertAlmostEqual(a, b, delta=18)
        self.assertEqual([t["material"] for t in self.report["not_ported"]["toon"]], ["ball1"])
        self.assertEqual(mtoon(balls[1], 1), mtoon(balls[1], -1))
        self.assertEqual(balls[0]["extensions"], balls[2]["extensions"])

    def test_spheres(self):
        files = {"add.bmp": fx.bmp24(2, 2, [[(9, 9, 9)] * 2] * 2)}
        add, multiply, sub, off = self.convert([{"sphere": 4, "sphere_mode": k} for k in (2, 1, 3, 0)], files)
        self.assertIn("matcapTexture", add["extensions"]["VRMC_materials_mtoon"])
        for other in (multiply, sub, off):
            self.assertNotIn("matcapTexture", other["extensions"]["VRMC_materials_mtoon"])
        self.assertEqual([(s["material"], s["mode"]) for s in self.report["not_ported"]["sphere_textures"]],
                         [("ball1", "multiply"), ("ball2", "sub-texture")])

    def test_outlines(self):
        edge = {"flags": 0x10, "edge": (1, 0.5, 0, 1), "edge_size": 1.2}
        plain, scaled, clear, zero, off = (
            m["extensions"]["VRMC_materials_mtoon"]
            for m in self.convert([edge, {**edge, "scale": lambda uv: 2 * uv[1]}, {**edge, "edge": (0, 0, 0, 0.5)},
                                   {**edge, "scale": lambda uv: 0}, {**edge, "flags": 0}]))
        self.assertEqual(plain["outlineWidthMode"], "screenCoordinates")
        self.assertAlmostEqual(plain["outlineWidthFactor"], 1.2 / 600, places=6)
        for got, want in zip(plain["outlineColorFactor"], (1, linear(0.5), 0)):
            self.assertAlmostEqual(got, want, places=5)
        self.assertAlmostEqual(clear["outlineWidthFactor"], 0.6 / 600, places=6)
        self.assertEqual(self.report["materials"]["translucent_outline_thinned"], ["ball2"])
        self.assertNotIn("outlineWidthMode", zero)
        self.assertNotIn("outlineWidthMode", off)
        # The width under each vertex must be its own scale, also at the far edge of the texture.
        texture = scaled["outlineWidthMultiplyTexture"]["index"]
        self.assertEqual(self.gltf["samplers"][self.gltf["textures"][texture]["sampler"]]["wrapT"], 33071)
        raw = zlib.decompress(self.image(texture)[41 : -16])
        for v in set(self.model.materials[4]["faces"]):
            x, y = (min(255, int(c * 256)) for c in self.model.vertices[v][2])
            width = raw[y * 769 + 1 + 3 * x + 1] / 255 * scaled["outlineWidthFactor"]
            self.assertAlmostEqual(width, 1.2 / 600 * self.model.edge_scales[v], delta=2e-5)

    def test_blended_materials_keep_the_file_order(self):
        glass = {"diffuse": (1, 1, 1, 0.5)}
        balls = self.convert([glass, {}, glass, {"diffuse": (1, 1, 1, 0)}, glass])
        found = [(m["extensions"]["VRMC_materials_mtoon"].get("transparentWithZWrite"),
                  m["extensions"]["VRMC_materials_mtoon"].get("renderQueueOffsetNumber")) for m in balls]
        self.assertEqual(found, [(True, 0), (None, None), (True, 1), (False, 0), (True, 2)])
        self.assertTrue(balls[0]["doubleSided"])
        balls = self.convert([glass] * 23)
        order = [m["extensions"]["VRMC_materials_mtoon"]["renderQueueOffsetNumber"] for m in balls]
        self.assertEqual((order, min(order), max(order)), (sorted(order), 0, 9))
        self.assertEqual(len(self.report["materials"]["draw_order_shared"]), 23)

    def test_read_rgb(self):
        rows = [bytes((x * 40 + y * 9 + k * 50) % 256 for x in range(5) for k in range(3)) for y in range(6)]
        self.assertEqual(image_png.read_rgb(rgb_png(rows, [4, 3, 2, 1, 0]), "png"), rows)
        rgba = [b"".join(row[i : i + 3] + b"\x80" for i in range(0, 15, 3)) for row in rows]
        self.assertEqual(image_png.read_rgb(fx.png(5, 6, rgba, filters=[1, 4]), "png"), rows)
        palette = bytes((1, 2, 3, 4, 5, 6))
        chunk = struct.pack(">I", 6) + b"PLTE" + palette + struct.pack(">I", zlib.crc32(b"PLTE" + palette))
        self.assertEqual(image_png.read_rgb(fx.png(2, 1, [b"\1\0"], color=3, extra=chunk), "png"), [bytes((4, 5, 6, 1, 2, 3))])
        with self.assertRaises(image_png.ImageError):
            image_png.read_rgb(b"\xff\xd8\xff", "jpeg")


class MaterialMorphTest(unittest.TestCase):
    @staticmethod
    def change(material, add, diffuse=None, ambient=None, edge_size=None):
        still = 0.0 if add else 1.0
        out = [still] * 28
        out[0:4] = diffuse or out[0:4]
        out[8:11] = ambient or out[8:11]
        out[15] = still if edge_size is None else edge_size
        return (material, add, *out)

    def test_material_morphs_become_colour_binds(self):
        model = fx.humanoid()
        hand = model.parts["左hand"][0]
        model.morphs = [
            ("赤", 8, [self.change(1, 0, diffuse=[1, 0.5, 0.5, 1], ambient=[1, 0.5, 0.5])]),
            ("薄い", 8, [self.change(2, 1, diffuse=[0, 0, 0, -0.75])]),
            ("消える", 8, [self.change(-1, 0, diffuse=[1, 1, 1, 0], edge_size=0)]),
            ("動く", 1, [(hand, 0.0, 1.0, 0.0)]),
            ("両方", 0, [(1, 0.5), (3, 1.0)]),
            ("変化なし", 8, [self.change(0, 0)]),
        ]
        with tempfile.TemporaryDirectory() as folder:
            gltf, _, report = cp.convert_pmx(fx.save(model, folder))
        custom = gltf["extensions"]["VRMC_vrm"]["expressions"]["custom"]
        self.assertEqual(set(custom), {"赤", "薄い", "消える", "動く", "両方"})
        colour, shade = custom["赤"]["materialColorBinds"]
        self.assertEqual((colour["material"], colour["type"], shade["type"]), (1, "color", "shadeColor"))
        # Diffuse (0.6, 0.5, 0.4) x 154/255 + ambient (0.4, 0.3, 0.2), halved in green and blue.
        for got, d, a, half in zip(colour["targetValue"], (0.6, 0.5, 0.4), (0.4, 0.3, 0.2), (1, 0.5, 0.5)):
            self.assertAlmostEqual(got, linear((d * 154 / 255 + a) * half), places=4)
        self.assertEqual(colour["targetValue"][3], 1.0)

        base = gltf["materials"][2]["pbrMetallicRoughness"]["baseColorFactor"]
        self.assertEqual(custom["薄い"]["materialColorBinds"],
                         [{"material": 2, "type": "color", "targetValue": [*base[:3], 0.25]}])
        self.assertEqual({m["alphaMode"] for m in gltf["materials"]}, {"BLEND"})
        self.assertEqual([b["targetValue"][3] for b in custom["消える"]["materialColorBinds"]], [0, 0, 0])
        self.assertEqual(report["morphs"]["material"]["消える"]["not_carried"], ["outline opacity or width"])
        self.assertEqual(custom["両方"]["materialColorBinds"][0]["targetValue"][3], 0.625)
        self.assertEqual(len(custom["両方"]["morphTargetBinds"]), 1)
        self.assertEqual(report["morphs"]["ported"], 5)
        self.assertEqual(report["not_ported"]["morphs"], {"material": ["変化なし"]})


if __name__ == "__main__":
    unittest.main()
