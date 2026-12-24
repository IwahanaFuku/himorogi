"""VRM 0.x MToon settings reach VRMC_materials_mtoon.

Synthetic data only. Run: python -m unittest discover -s Tests/py-core
"""

import copy
import json
import math
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "web-viewer" / "py-core"))

import convert_mtoon as cm  # noqa: E402
import convert_version as cv  # noqa: E402


def entry(name="M", floats=None, vectors=None, textures=None, **extra):
    return {
        "name": name,
        "shader": "VRM/MToon",
        "renderQueue": 2000,
        "floatProperties": {"_BlendMode": 0, "_CullMode": 2, **(floats or {})},
        "vectorProperties": {"_Color": [1, 1, 1, 1], **(vectors or {})},
        "textureProperties": textures or {},
        "keywordMap": {},
        "tagMap": {"RenderType": "Opaque"},
        **extra,
    }


def convert(*entries):
    gltf = {
        "asset": {"version": "2.0"},
        "extensionsUsed": ["VRM", "KHR_materials_unlit"],
        "nodes": [{"name": "Hips"}],
        "textures": [{"source": 0} for _ in range(9)],
        "materials": [
            {
                "name": e.get("name", ""),
                "pbrMetallicRoughness": {"metallicFactor": 0, "roughnessFactor": 0.9},
                "extensions": {"KHR_materials_unlit": {}},
            }
            for e in entries
        ],
        "extensions": {
            "VRM": {
                "specVersion": "0.0",
                "humanoid": {"humanBones": [{"bone": "hips", "node": 0}]},
                "materialProperties": list(entries),
            }
        },
    }
    before = copy.deepcopy(gltf)
    out, report = cv.convert_version(gltf, "1.0")
    assert gltf == before
    return out, report


def mtoon(out, index=0):
    return out["materials"][index]["extensions"]["VRMC_materials_mtoon"]


class Values(unittest.TestCase):
    def assertColor(self, got, want):
        self.assertEqual(len(got), len(want))
        for a, b in zip(got, want):
            self.assertAlmostEqual(a, b, places=5)

    def test_colors_textures_and_shading(self):
        out, report = convert(
            entry(
                floats={
                    "_ShadeShift": -0.1,
                    "_ShadeToony": 0.5,
                    "_IndirectLightIntensity": 0.25,
                    "_BumpScale": 0.7,
                },
                vectors={"_Color": [0.5, 1, 0, 0.8], "_ShadeColor": [0.5, 0.25, 1, 1]},
                textures={"_MainTex": 1, "_ShadeTexture": 2, "_BumpMap": 3},
            )
        )
        material, m = out["materials"][0], mtoon(out)
        self.assertEqual(m["specVersion"], "1.0")
        self.assertColor(material["pbrMetallicRoughness"]["baseColorFactor"], [0.214041, 1, 0, 0.8])
        self.assertColor(m["shadeColorFactor"], [0.214041, 0.050876, 1])
        self.assertEqual(material["pbrMetallicRoughness"]["baseColorTexture"], {"index": 1})
        self.assertEqual(m["shadeMultiplyTexture"], {"index": 2})
        self.assertEqual(material["normalTexture"], {"index": 3, "scale": 0.7})
        # 0.x range is [-0.1, lerp(1, -0.1, 0.5)] = [-0.1, 0.45].
        self.assertAlmostEqual(m["shadingToonyFactor"], (2 - 0.55) / 2, places=6)
        self.assertAlmostEqual(m["shadingShiftFactor"], -0.175, places=6)
        self.assertAlmostEqual(m["giEqualizationFactor"], 0.75, places=6)
        self.assertEqual(report["summary"]["information_loss_count"], 0)
        self.assertEqual(report["summary"]["kept_unconvertible_count"], 0)

    def test_lit_boundary_is_the_same_in_both_shaders(self):
        for shift, toony in ((0.0, 0.9), (-0.3, 0.2), (0.4, 0.0), (-0.5, 1.0)):
            out, _ = convert(entry(floats={"_ShadeShift": shift, "_ShadeToony": toony}))
            m = mtoon(out)
            low, high = -1 + m["shadingToonyFactor"], 1 - m["shadingToonyFactor"]
            self.assertAlmostEqual(low - m["shadingShiftFactor"], shift, places=5)
            self.assertAlmostEqual(high - m["shadingShiftFactor"], 1 + (shift - 1) * toony, places=5)

    def test_outline(self):
        world, _ = convert(
            entry(
                floats={"_OutlineWidthMode": 1, "_OutlineWidth": 0.2, "_OutlineColorMode": 1, "_OutlineLightingMix": 0.3},
                vectors={"_OutlineColor": [0.5, 0, 0, 1]},
                textures={"_OutlineWidthTexture": 4},
            )
        )
        m = mtoon(world)
        self.assertEqual(m["outlineWidthMode"], "worldCoordinates")
        self.assertAlmostEqual(m["outlineWidthFactor"], 0.002)
        self.assertEqual(m["outlineWidthMultiplyTexture"], {"index": 4})
        self.assertColor(m["outlineColorFactor"], [0.214041, 0, 0])
        self.assertAlmostEqual(m["outlineLightingMixFactor"], 0.3)
        screen, _ = convert(entry(floats={"_OutlineWidthMode": 2, "_OutlineWidth": 0.2, "_OutlineLightingMix": 0.3}))
        self.assertEqual(mtoon(screen)["outlineWidthMode"], "screenCoordinates")
        self.assertAlmostEqual(mtoon(screen)["outlineWidthFactor"], 0.001)
        self.assertEqual(mtoon(screen)["outlineLightingMixFactor"], 0)  # Fixed color mode.
        none, _ = convert(entry(floats={"_OutlineWidth": 0.2}))
        self.assertEqual((mtoon(none)["outlineWidthMode"], mtoon(none)["outlineWidthFactor"]), ("none", 0))

    def test_rim_matcap_emission_and_uv_animation(self):
        out, report = convert(
            entry(
                floats={
                    "_RimFresnelPower": 3,
                    "_RimLift": 0.1,
                    "_RimLightingMix": 0.5,
                    "_UvAnimScrollX": 0.1,
                    "_UvAnimScrollY": 0.2,
                    "_UvAnimRotation": 0.5,
                },
                vectors={"_RimColor": [1, 0.5, 0, 1], "_EmissionColor": [2, 1, 0, 1]},
                textures={"_SphereAdd": 5, "_RimTexture": 6, "_EmissionMap": 7, "_UvAnimMaskTexture": 8},
            )
        )
        material, m = out["materials"][0], mtoon(out)
        self.assertEqual(m["matcapTexture"], {"index": 5})
        self.assertEqual(m["matcapFactor"], [1, 1, 1])
        self.assertColor(m["parametricRimColorFactor"], [1, 0.214041, 0])
        self.assertEqual((m["parametricRimFresnelPowerFactor"], m["parametricRimLiftFactor"]), (3, 0.1))
        self.assertEqual(m["rimMultiplyTexture"], {"index": 6})
        self.assertEqual(material["emissiveFactor"], [1, 0.5, 0])
        self.assertEqual(material["extensions"]["KHR_materials_emissive_strength"], {"emissiveStrength": 2})
        self.assertIn("KHR_materials_emissive_strength", out["extensionsUsed"])
        self.assertEqual(material["emissiveTexture"], {"index": 7})
        self.assertEqual(m["uvAnimationMaskTexture"], {"index": 8})
        self.assertEqual((m["uvAnimationScrollXSpeedFactor"], m["uvAnimationScrollYSpeedFactor"]), (0.1, -0.2))
        self.assertAlmostEqual(m["uvAnimationRotationSpeedFactor"], math.pi, places=5)
        self.assertEqual(
            [i["source_path"] for i in report["information_loss"]],
            ["VRM.materialProperties[0].floatProperties._RimLightingMix"],
        )

    def test_main_texture_placement_applies_to_all_but_matcap(self):
        out, _ = convert(
            entry(vectors={"_MainTex": [0.1, 0.2, 0.5, 0.25]}, textures={"_MainTex": 0, "_RimTexture": 1, "_SphereAdd": 2})
        )
        want = {"KHR_texture_transform": {"offset": [0.1, 0.55], "scale": [0.5, 0.25]}}
        base = out["materials"][0]["pbrMetallicRoughness"]["baseColorTexture"]
        self.assertEqual(base["extensions"], want)
        self.assertEqual(mtoon(out)["rimMultiplyTexture"]["extensions"], want)
        self.assertNotIn("extensions", mtoon(out)["matcapTexture"])
        self.assertIn("KHR_texture_transform", out["extensionsUsed"])

    def test_missing_shade_texture_uses_the_main_texture_and_is_noted(self):
        out, report = convert(entry(textures={"_MainTex": 1}))
        self.assertEqual(mtoon(out)["shadeMultiplyTexture"], {"index": 1})
        self.assertIn("shade texture was empty", json.dumps(report["converted"]))

    def test_defaults_are_those_of_the_old_shader(self):
        m = mtoon(convert(entry())[0])
        self.assertColor(m["shadeColorFactor"], [0.933107, 0.620916, 0.710566])
        self.assertAlmostEqual(m["shadingToonyFactor"], 0.95)
        self.assertAlmostEqual(m["shadingShiftFactor"], -0.05)
        self.assertAlmostEqual(m["giEqualizationFactor"], 0.9)


class Rendering(unittest.TestCase):
    def test_alpha_and_culling(self):
        out, report = convert(
            entry(floats={"_BlendMode": 0, "_CullMode": 0}),
            entry(floats={"_BlendMode": 1, "_Cutoff": 0.3}),
            entry(floats={"_BlendMode": 2, "_CullMode": 1}),
            entry(floats={"_BlendMode": 3}),
        )
        mats = out["materials"]
        self.assertEqual([m["alphaMode"] for m in mats], ["OPAQUE", "MASK", "BLEND", "BLEND"])
        self.assertEqual(mats[1]["alphaCutoff"], 0.3)
        self.assertEqual([m["doubleSided"] for m in mats], [True, False, True, False])
        self.assertEqual([mtoon(out, i)["transparentWithZWrite"] for i in range(4)], [False, False, False, True])
        self.assertEqual([i["reason"] for i in report["information_loss"]], ["vrm1_no_front_face_culling"])

    def test_draw_order_is_kept(self):
        queues = [3000, 2990, 3000, 2950]
        entries = [entry(floats={"_BlendMode": 2}, renderQueue=q) for q in queues]
        entries += [entry(floats={"_BlendMode": 3}, renderQueue=q) for q in (2510, 2501)]
        out, _ = convert(*entries)
        offsets = [mtoon(out, i)["renderQueueOffsetNumber"] for i in range(6)]
        self.assertEqual(offsets, [0, -1, 0, -2, 1, 0])

    def test_too_many_draw_order_steps_are_recorded(self):
        out, report = convert(*[entry(floats={"_BlendMode": 2}, renderQueue=2900 + i) for i in range(12)])
        self.assertEqual(min(mtoon(out, i)["renderQueueOffsetNumber"] for i in range(12)), -9)
        self.assertEqual(
            [i["reason"] for i in report["information_loss"]], ["vrm1_render_queue_range"] * 2
        )


class NothingIsDroppedSilently(unittest.TestCase):
    def test_values_without_a_new_home_are_recorded(self):
        _, report = convert(
            entry(
                floats={"_ReceiveShadowRate": 0.5, "_ShadingGradeRate": 1, "_LightColorAttenuation": 0.2, "_Custom": 7},
                vectors={"_ShadeTexture": [0, 0, 2, 2], "_Tint": [1, 0, 0, 1]},
                textures={"_ShadingGradeTexture": 3, "_Other": 4, "_RimTexture": 99},
                custom="x",
            )
        )
        prefix = "VRM.materialProperties[0]."
        lost = {i["source_path"].removeprefix(prefix): i["original_value"] for i in report["information_loss"]}
        self.assertEqual(
            lost,
            {
                "floatProperties._ReceiveShadowRate": 0.5,
                "floatProperties._LightColorAttenuation": 0.2,
                "vectorProperties._ShadeTexture": [0, 0, 2, 2],
                "textureProperties._ShadingGradeTexture": 3,
            },
        )
        kept = {i["source_path"].removeprefix(prefix) for i in report["kept_unconvertible"]}
        self.assertEqual(
            kept,
            {
                "floatProperties._Custom",
                "vectorProperties._Tint",
                "textureProperties._Other",
                "textureProperties._RimTexture",
                "custom",
            },
        )

    def test_other_shaders_are_kept_one_by_one(self):
        unlit = {"name": "U", "shader": "VRM/UnlitTexture", "floatProperties": {"_Cutoff": 0.5}}
        out, report = convert(entry("A"), unlit)
        self.assertIn("VRMC_materials_mtoon", out["materials"][0]["extensions"])
        self.assertNotIn("VRMC_materials_mtoon", out["materials"][1]["extensions"])
        self.assertEqual(
            [i["source_path"] for i in report["kept_unconvertible"]], ["VRM.materialProperties[1]"]
        )
        self.assertIn("VRM/UnlitTexture", json.dumps(out))

    def test_mtoon_stage_keeps_the_result(self):
        out, _ = convert(entry(floats={"_OutlineWidthMode": 1}))
        again, _ = cm.convert_gltf_to_mtoon(out)
        self.assertEqual(again["materials"], out["materials"])


if __name__ == "__main__":
    unittest.main()
