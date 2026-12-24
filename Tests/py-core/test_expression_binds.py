"""Regression tests for the 2026-12-20 round-trip losses (synthetic data only).

Run: python -m unittest discover -s Tests/py-core
"""

import copy
import filecmp
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CORE = REPO / "web-viewer" / "py-core"
sys.path.insert(0, str(CORE))

import convert_expressions as ce  # noqa: E402
import convert_expressions_v0 as ce0  # noqa: E402
import convert_version as cv  # noqa: E402


def node(name, mesh=None, active=None, children=None):
    n = {"name": name}
    if mesh is not None:
        n["mesh"] = mesh
    if active is not None:
        n["extras"] = {"himorogi": {"activeSelf": active}}
    if children:
        n["children"] = children
    return n


def mesh(name, targets, material=0):
    return {
        "name": name,
        "primitives": [
            {
                "attributes": {"POSITION": 0},
                "material": material,
                "targets": [{"POSITION": 0} for _ in targets],
            }
        ],
        "extras": {"targetNames": list(targets)},
    }


def scene(nodes, meshes, materials=("Skin",)):
    return {
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": list(range(len(nodes)))}],
        "nodes": nodes,
        "meshes": meshes,
        "materials": [{"name": m} for m in materials],
        "accessors": [{"componentType": 5126, "count": 3, "type": "VEC3"}],
    }


def presets(gltf):
    vrm = gltf.get("extensions", {}).get("VRMC_vrm", {})
    return vrm.get("expressions", {}).get("preset", {})


def proposals(report):
    return {(p["node_name"], p["morph_name"]): p["reason"] for p in report["proposals"]}


class NeutralFalsePositive(unittest.TestCase):
    """'default' inside a shape-key name is not a neutral face."""

    def avatar(self):
        return scene(
            [
                node("Face", 0, True),
                node("Body", 1, True),
                node("Tie", 2, False),
                node("HairA", 3, False),
                node("HairB", 4, False),
            ],
            [
                mesh("Face", ["vrc.v_aa", "smile"]),
                mesh("Body", ["Shrink_leg", "Shrink_sock (default)"]),
                mesh("Tie", ["Shrink_tie (default)"]),
                mesh("HairA", ["Default hair"]),
                mesh("HairB", ["Default hair"]),
            ],
        )

    def test_shape_keys_are_proposed_not_bound(self):
        out, report = ce.map_expressions(self.avatar())
        self.assertNotIn("neutral", presets(out))
        self.assertIn("neutral", report["missing_presets"])
        got = proposals(report)
        for key in (
            ("Body", "Shrink_sock (default)"),
            ("Tie", "Shrink_tie (default)"),
            ("HairA", "Default hair"),
            ("HairB", "Default hair"),
        ):
            self.assertEqual(got.get(key), "low_confidence", key)

    def test_index_zero_on_active_node_is_bound(self):
        out, _ = ce.map_expressions(self.avatar())
        self.assertEqual(
            presets(out)["aa"]["morphTargetBinds"],
            [{"node": 0, "index": 0, "weight": 1.0}],
        )

    def test_v0_mapping_shares_the_rule(self):
        out, _ = ce0.map_expressions_v0(self.avatar())
        groups = out["extensions"]["VRM"]["blendShapeMaster"]["blendShapeGroups"]
        self.assertNotIn("neutral", {g["presetName"] for g in groups if g.get("binds")})

    def test_real_neutral_names_still_match(self):
        for name in (
            "Default", "normal", "標準", "デフォルト", "Neutral",
            "face_neutral", "ニュートラル", "通常顔", "真顔2",
        ):
            with self.subTest(name=name):
                out, _ = ce.map_expressions(
                    scene([node("Face", 0)], [mesh("Face", ["x", name])])
                )
                self.assertEqual(
                    presets(out)["neutral"]["morphTargetBinds"],
                    [{"node": 0, "index": 1, "weight": 1.0}],
                )

    def test_exact_only_must_be_listed_in_exact(self):
        data = json.loads(
            (CORE / "rules" / "expression_presets.json").read_text(encoding="utf-8")
        )
        data["presets"]["neutral"]["exact_only"] = ["typo"]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "d.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(ce.ExpressionDictionaryError):
                ce.load_expression_dictionary(path)


class InactiveNodes(unittest.TestCase):
    """UniVRM drops binds on inactive objects, so they are reported up front."""

    def test_inactive_self_and_ancestor(self):
        gltf = scene(
            [
                node("Face", 0, True),
                node("Hidden", 0, False),
                node("Group", None, False, children=[3]),
                node("UnderGroup", 0, True),
            ],
            [mesh("Face", ["smile"])],
        )
        before = copy.deepcopy(gltf)
        out, report = ce.map_expressions(gltf)
        self.assertEqual(gltf, before)
        self.assertEqual(
            presets(out)["happy"]["morphTargetBinds"],
            [{"node": 0, "index": 0, "weight": 1.0}],
        )
        got = proposals(report)
        self.assertEqual(got[("Hidden", "smile")], "inactive_node")
        self.assertEqual(got[("UnderGroup", "smile")], "inactive_node")

    def test_without_flag_nothing_changes(self):
        out, report = ce.map_expressions(
            scene([node("A", 0), node("B", 0)], [mesh("M", ["smile"])])
        )
        self.assertEqual(len(presets(out)["happy"]["morphTargetBinds"]), 2)
        self.assertEqual(report["proposals"], [])


class VersionRoundTrip(unittest.TestCase):
    """The core itself keeps index-0 binds and materials without a renderer."""

    def test_1_to_0_to_1(self):
        gltf = scene(
            [node("Face", 0), node("Hair", 1)],
            [mesh("Face", ["neutral"]), mesh("Hair", ["neutral"])],
            ("Skin", "Unused_MToon"),
        )
        v1, _ = ce.map_expressions(gltf)
        want = presets(v1)["neutral"]["morphTargetBinds"]
        self.assertEqual([(b["node"], b["index"]) for b in want], [(0, 0), (1, 0)])
        v0, _ = cv.convert_vrm1_to_vrm0(v1)
        back, _ = cv.convert_vrm0_to_vrm1(v0)
        self.assertEqual(presets(back)["neutral"]["morphTargetBinds"], want)
        self.assertEqual(
            [m["name"] for m in back["materials"]], ["Skin", "Unused_MToon"]
        )


class CoreCopies(unittest.TestCase):
    def test_preview_copy_is_identical(self):
        other = REPO / "web-viewer" / "preview" / "py-core"

        def files(root):
            return sorted(
                p.relative_to(root)
                for p in root.rglob("*")
                if p.is_file() and "__pycache__" not in p.parts
            )

        self.assertEqual(files(CORE), files(other))
        for rel in files(CORE):
            self.assertTrue(filecmp.cmp(CORE / rel, other / rel, shallow=False), rel)


if __name__ == "__main__":
    unittest.main()
