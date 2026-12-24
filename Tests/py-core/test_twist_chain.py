"""The twist stage on models with several skins, and without a forearm chain.

Synthetic data only. Run: python -m unittest discover -s Tests/py-core
"""

import base64
import copy
import struct
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "web-viewer" / "py-core"))

import convert_twist as ct  # noqa: E402
import himorogi_pipeline as hp  # noqa: E402

PRESET = {"name": "twist-only", "stages": [{"stage": "twist", "options": {}}]}
NAMES = ["Hips", "Hair", "ArmL", "ForearmL", "HandL", "ArmR", "ForearmR", "HandR"]
PARENTS = [None, 0, 0, 2, 3, 0, 5, 6]
BONES = {
    "hips": 0,
    "leftUpperArm": 2,
    "leftLowerArm": 3,
    "leftHand": 4,
    "rightUpperArm": 5,
    "rightLowerArm": 6,
    "rightHand": 7,
}


def avatar(skins, bones=BONES, buffers=True):
    nodes = []
    for index, name in enumerate(NAMES):
        side = 1.0 if name.endswith("L") else -1.0
        node = {"name": name, "translation": [side * 0.2, 0.0, 0.0]}
        children = [i for i, parent in enumerate(PARENTS) if parent == index]
        if children:
            node["children"] = children
        nodes.append(node)
    nodes += [{"name": f"Mesh{i}", "mesh": 0, "skin": i} for i in range(len(skins))]
    gltf = {
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0, *range(len(NAMES), len(nodes))]}],
        "nodes": nodes,
        "meshes": [{"primitives": [{"attributes": {}}]}],
        "skins": [{"joints": list(joints)} for joints in skins],
        "extensionsUsed": ["VRMC_vrm"],
        "extensions": {
            "VRMC_vrm": {
                "specVersion": "1.0",
                "humanoid": {"humanBones": {k: {"node": v} for k, v in bones.items()}},
            }
        },
    }
    if buffers:
        add_vertices(gltf, skins)
    return gltf


def add_vertices(gltf, skins):
    """One mesh per skin: a vertex halfway along each forearm that the skin has."""
    data = bytearray()
    gltf["accessors"], gltf["bufferViews"], gltf["meshes"] = [], [], []

    def add(rows, fmt, ctype, kind):
        raw = b"".join(struct.pack(fmt, *row) for row in rows)
        gltf["bufferViews"].append({"buffer": 0, "byteOffset": len(data), "byteLength": len(raw)})
        gltf["accessors"].append(
            {"bufferView": len(gltf["bufferViews"]) - 1, "componentType": ctype, "count": len(rows), "type": kind}
        )
        data.extend(raw)
        return len(gltf["accessors"]) - 1

    for index, joints in enumerate(skins):
        # Without inverse bind matrices, positions are relative to the joint.
        found = [(joints.index(n), x) for n, x in ((3, 0.1), (6, -0.1)) if n in joints] or [(0, 0.0)]
        attributes = {
            "POSITION": add([(x, 0.02, 0.0) for _, x in found], "<3f", 5126, "VEC3"),
            "JOINTS_0": add([(j, 0, 0, 0) for j, _ in found], "<4B", 5121, "VEC4"),
            "WEIGHTS_0": add([(1.0, 0.0, 0.0, 0.0) for _ in found], "<4f", 5126, "VEC4"),
        }
        gltf["meshes"].append({"primitives": [{"attributes": attributes}]})
        gltf["nodes"][len(NAMES) + index]["mesh"] = index
    uri = "data:application/octet-stream;base64," + base64.b64encode(bytes(data)).decode("ascii")
    gltf["buffers"] = [{"byteLength": len(data), "uri": uri}]


class SkinChoice(unittest.TestCase):
    def test_uses_the_skin_that_has_the_forearms(self):
        out, report = ct.generate_twist_bones(avatar([[0, 1], [0, 2, 3, 4, 5, 6, 7]]))
        self.assertEqual(report["skin_index"], 1)
        self.assertEqual(report["summary"]["chains_processed"], 2)
        self.assertEqual(out["skins"][0], {"joints": [0, 1]})
        self.assertEqual(len(report["added_bones"]), report["summary"]["bones_added"])
        self.assertGreater(len(out["nodes"]), len(NAMES) + 2)

    def test_first_skin_is_kept_when_it_already_fits(self):
        _, report = ct.generate_twist_bones(avatar([[0, 2, 3, 4, 5, 6, 7], [0, 3, 6]]))
        self.assertEqual(report["skin_index"], 0)

    def test_arms_in_separate_skins(self):
        _, report = ct.generate_twist_bones(avatar([[0, 1], [0, 2, 3, 4], [0, 5, 6, 7]]))
        self.assertEqual(report["summary"]["chains_processed"], 2)

    def test_explicit_skin_is_respected(self):
        with self.assertRaises(ct.ChainNotFoundError):
            ct.generate_twist_bones(avatar([[0, 1], [0, 2, 3, 4, 5, 6, 7]]), skin_index=0)


class NoChain(unittest.TestCase):
    def check_skipped(self, gltf):
        before = copy.deepcopy(gltf)
        out, report = hp.run_pipeline(gltf, preset=PRESET, include_stage_reports=True)
        self.assertEqual(report["status"], "ok")
        self.assertEqual(out, before)
        stage = report["stages"][0]
        self.assertEqual(stage["status"], "ok")
        self.assertIn("not applied", stage["headline"])
        self.assertEqual(
            stage["stage_report"]["not_applied"]["reason"], "target_chain_not_found"
        )
        self.assertTrue(stage["stage_report"]["not_applied"]["detail"])

    def test_model_without_forearms_goes_on_unchanged(self):
        gltf = avatar([[0, 1]], {"hips": 0})
        for index, node in enumerate(gltf["nodes"]):
            node["name"] = f"part{index}"
        self.check_skipped(gltf)

    def test_forearms_without_any_skin_weight(self):
        self.check_skipped(avatar([[0, 1]]))

    def test_broken_input_still_fails(self):
        gltf = avatar([[0, 1]])
        del gltf["skins"]
        _, report = hp.run_pipeline(gltf, preset=PRESET)
        self.assertEqual(report["status"], "failed")


if __name__ == "__main__":
    unittest.main()
