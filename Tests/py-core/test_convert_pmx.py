"""PMX to VRM 1.0 conversion, checked with arithmetic written apart from the core.

Synthetic data only. Run: python -m unittest discover -s Tests/py-core
"""

import json
import math
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CORE = REPO / "web-viewer" / "py-core"
sys.path.insert(0, str(CORE))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import convert_pmx as cp  # noqa: E402
import glb_io  # noqa: E402
import pmx_fixture as fx  # noqa: E402
import vrm_lint  # noqa: E402
import vrm_output_verify  # noqa: E402

TYPES = {5121: "B", 5123: "H", 5125: "I", 5126: "f"}
SIZES = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4, "MAT4": 16}
U = 0.08  # expected metres per PMX unit


class Vrm:
    """Reads the output file back without using the converter."""

    def __init__(self, gltf, data):
        self.gltf, self.data = gltf, data
        self.nodes = gltf["nodes"]
        self.parent = {c: i for i, n in enumerate(self.nodes) for c in n.get("children", ())}
        self.human = {k: v["node"] for k, v in gltf["extensions"]["VRMC_vrm"]["humanoid"]["humanBones"].items()}
        self.by_name = {n["name"]: i for i, n in enumerate(self.nodes)}

    def rows(self, view, kind, component, count, start=0):
        view = self.gltf["bufferViews"][view]
        fmt = f"<{SIZES[kind]}{TYPES[component]}"
        start += view["byteOffset"]
        step = struct.calcsize(fmt)
        return [struct.unpack_from(fmt, self.data, start + i * step) for i in range(count)]

    def read(self, index):
        acc = self.gltf["accessors"][index]
        if "bufferView" in acc:
            return self.rows(acc["bufferView"], acc["type"], acc["componentType"], acc["count"])
        out = [(0.0,) * SIZES[acc["type"]]] * acc["count"]
        s = acc["sparse"]
        where = self.rows(s["indices"]["bufferView"], "SCALAR", s["indices"]["componentType"], s["count"])
        for (i,), v in zip(where, self.rows(s["values"]["bufferView"], acc["type"], 5126, s["count"])):
            out[i] = v
        return out

    def world(self, node):
        total = [0.0, 0.0, 0.0]
        while node is not None:
            total = [a + b for a, b in zip(total, self.nodes[node].get("translation", (0, 0, 0)))]
            node = self.parent.get(node)
        return total

    def up(self, node):
        while node in self.parent:
            node = self.parent[node]
            yield node

    def constraint(self, name):
        ext = self.nodes[self.by_name[name]].get("extensions", {})
        return ext.get("VRMC_node_constraint", {}).get("constraint")

    def primitives(self):
        for mesh in self.gltf["meshes"]:
            yield from mesh["primitives"]


def sub(a, b):
    return [x - y for x, y in zip(a, b)]


def cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def dot(a, b):
    return sum(x * y for x, y in zip(a, b))


class ConvertTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def convert(self, model=None, **options):
        self.model = model or fx.humanoid()
        path = fx.save(self.model, self.dir / "model")
        gltf, data, self.report = cp.convert_pmx(path, **options)
        blob = glb_io.build_glb(gltf, data)
        parsed = glb_io.parse_glb_detailed(blob)
        return Vrm(parsed.gltf, parsed.bin_chunk)

    def located(self, vrm):
        """PMX vertex index -> (position, normal, joints, weights) in the output.

        Relies only on the documented order: vertices in order of first use.
        """
        out = {}
        for primitive in vrm.primitives():
            faces = self.model.materials[primitive["material"]]["faces"]
            a = primitive["attributes"]
            keys = ("POSITION", "NORMAL", "JOINTS_0", "WEIGHTS_0", "TEXCOORD_0")
            rows = list(zip(*(vrm.read(a[k]) for k in keys)))
            for v, row in zip(dict.fromkeys(faces), rows, strict=True):
                out[v] = row
        return out

    def near(self, got, want, places=5):
        for a, b in zip(got, want, strict=True):
            self.assertAlmostEqual(a, b, places=places)

    # -- shape ---------------------------------------------------------------

    def test_body_keeps_its_shape_and_faces_plus_z(self):
        vrm = self.convert()
        found = self.located(vrm)
        self.assertEqual(set(found), set(range(len(self.model.vertices))))
        still = [n for n in ("body", "belt", "face", "左thigh", "右shin")]
        for part in still:
            for v in set(self.model.parts[part]):
                (x, y, z), (nx, ny, nz), uv, *_ = self.model.vertices[v]
                self.near(found[v][0], (x * U, y * U, -z * U))
                self.near(found[v][1], (nx, ny, -nz))
                self.near(found[v][4], uv)

    def test_front_faces_point_outward(self):
        vrm = self.convert()
        for primitive in vrm.primitives():
            points = vrm.read(primitive["attributes"]["POSITION"])
            index = [i for (i,) in vrm.read(primitive["indices"])]
            volume = 0.0
            for k in range(0, len(index), 3):
                a, b, c = (points[i] for i in index[k : k + 3])
                volume += dot(a, cross(b, c)) / 6
            self.assertGreater(volume, 1e-4)

    def test_arms_become_a_t_pose(self):
        vrm = self.convert()
        for side, s, ja in (("left", 1, "左"), ("right", -1, "右")):
            shoulder, elbow, wrist, finger = (
                vrm.world(vrm.human[side + n]) for n in ("UpperArm", "LowerArm", "Hand", "MiddleProximal")
            )
            self.near(shoulder, (1.4 * U * s, 15.6 * U, 0))
            # Three units of upper arm, three of forearm, 0.9 of palm: all along X.
            self.near(elbow, (4.4 * U * s, 15.6 * U, 0))
            self.near(wrist, (7.4 * U * s, 15.6 * U, 0))
            self.near(finger, (8.3 * U * s, 15.6 * U, 0))
            found = self.located(vrm)
            for part, half in (("upper", 0.3), ("lower", 0.25), ("hand", 0.2)):
                for v in set(self.model.parts[ja + part]):
                    (x, y, z), normal, joints, weights, _ = found[v]
                    self.near((abs(y - 15.6 * U), abs(z)), (half * U, half * U))
                    self.assertAlmostEqual(normal[0], 0, places=5)
                    self.assertGreater((y - 15.6 * U) * normal[1], 0)

    def test_bone_axes_and_bind_pose(self):
        vrm = self.convert()
        skin = vrm.gltf["skins"][0]
        for node, matrix in zip(skin["joints"], vrm.read(skin["inverseBindMatrices"]), strict=True):
            self.assertNotIn("rotation", vrm.nodes[node])
            self.assertEqual([matrix[i] for i in (0, 5, 10, 15)], [1, 1, 1, 1])
            self.near([-v for v in matrix[12:15]], vrm.world(node))

    # -- humanoid ------------------------------------------------------------

    def test_humanoid_tree_follows_the_vrm_table(self):
        for under in ("下半身", "センター", "腰"):
            for d_bones in (True, False):
                with self.subTest(under=under, d_bones=d_bones):
                    vrm = self.convert(fx.humanoid(under, d_bones))
                    names = {v: k for k, v in vrm.human.items()}
                    self.assertEqual(len(names), len(vrm.human))
                    expected = {"spine": "hips", "chest": "spine", "neck": "chest", "head": "neck",
                                "leftEye": "head"}
                    for s in ("left", "right"):
                        expected.update({
                            f"{s}Shoulder": "chest", f"{s}UpperArm": f"{s}Shoulder",
                            f"{s}LowerArm": f"{s}UpperArm", f"{s}Hand": f"{s}LowerArm",
                            f"{s}UpperLeg": "hips", f"{s}LowerLeg": f"{s}UpperLeg",
                            f"{s}Foot": f"{s}LowerLeg"})
                    for bone, parent in expected.items():
                        above = next(n for n in vrm.up(vrm.human[bone]) if n in names)
                        self.assertEqual(names[above], parent, bone)
                    self.near(vrm.world(vrm.human["hips"]), (0, 11 * U, 0))
                    hips = vrm.world(vrm.human["hips"])
                    self.assertGreater(vrm.world(vrm.human["spine"])[1], hips[1])

    def test_english_names(self):
        table = {"上半身": "upper body", "上半身2": "upper body2", "下半身": "lower body", "首": "neck", "頭": "head"}
        for ja, side in (("左", "_L"), ("右", "_R")):
            for a, b in (("腕", "arm"), ("ひじ", "elbow"), ("手首", "wrist"), ("足", "leg"), ("ひざ", "knee"),
                         ("足首", "ankle"), ("肩", "shoulder")):
                table[ja + a] = b + side
        model = fx.humanoid()
        model.bones = [
            (table.get(n, n), table.get(p, p), pos,
             {k: ((table.get(v[0], v[0]), v[1]) if k == "grant" else
                  (table.get(v[0], v[0]), [table.get(x, x) for x in v[1]]) if k == "ik" else v)
              for k, v in extra.items()})
            for n, p, pos, extra in model.bones
        ]
        vrm = self.convert(model)
        self.assertEqual(vrm.nodes[vrm.human["leftUpperArm"]]["name"], "arm_L")
        self.assertIn("rightFoot", vrm.human)

    def test_missing_required_bones_are_named(self):
        model = fx.humanoid(d_bones=False)
        model.bones = [("右のすね" if b[0] == "右ひざ" else b[0], "右のすね" if b[1] == "右ひざ" else b[1], b[2],
                        {**b[3], "ik": (b[3]["ik"][0], [])} if "ik" in b[3] else b[3]) for b in model.bones]
        for i, v in enumerate(model.vertices):
            if model.bone("右のすね") in v[4]:
                self.assertTrue(i >= 0)
        with self.assertRaisesRegex(cp.PmxConversionError, r"右ひざ（rightLowerLeg）"):
            self.convert(model)

    def renamed(self, table, model=None):
        """The figure with other bone names. The table is applied to every reference."""
        model = model or fx.humanoid()
        new = lambda n: table.get(n, n)  # noqa: E731
        model.bones = [
            (new(n), new(p), at, {k: (new(v[0]), v[1]) if k == "grant" else
                                  (new(v[0]), [new(x) for x in v[1]]) if k == "ik" else v for k, v in extra.items()})
            for n, p, at, extra in model.bones
        ]
        return model

    def test_spellings_of_bone_names(self):
        """The same figure must be found under every spelling, with the same joints."""
        sided = ("肩", "腕", "ひじ", "手首", "足", "ひざ", "足首", "中指１")
        middle = ("下半身", "上半身", "上半身2", "首", "頭")
        full = {n: n.replace("2", "２") + " " for n in middle}
        spellings = {
            "full width": ({**full}, "{s}{n}", sided, "左右"),
            "suffix": ({}, "{n}.{s}", sided, "LR"),
            "kanji": ({}, "{s}{n}", ("肩", "腕", "肘", "手首", "足", "膝", "足首", "中指1"), "左右"),
            "katakana": ({}, "{s}{n}", ("肩", "腕", "ヒジ", "手首", "足", "ヒザ", "足首", "中指1"), "左右"),
            "english": (dict(zip(middle, ("LowerBody", "upper_body", "upper body 2", "Neck", "HEAD"))), "{n}_{s}",
                        ("shoulder", "arm", "elbow", "wrist", "leg", "knee", "ankle", "middle1"), "LR"),
            "camel": (dict(zip(middle, ("lowerBody", "upperBody", "upperBody2", "neck", "head"))), "{n}{s}",
                      ("shoulder", "arm", "elbow", "wrist", "leg", "knee", "ankle", "middle1"), "LR"),
            "no gap": (dict(zip(middle, ("lowerbody", "upperbody", "upperbody2", "neck", "head"))), "{s}{n}",
                       ("shoulder", "arm", "elbow", "wrist", "leg", "knee", "ankle", "middle1"), "lr"),
            "unity": (dict(zip(middle, ("Hips", "Spine", "Chest", "Neck", "Head"))), "{s}{n}",
                      ("Shoulder", "UpperArm", "LowerArm", "Hand", "UpperLeg", "LowerLeg", "Foot", "MiddleProximal"),
                      ("Left", "Right")),
            "mixamo": (dict(zip(middle, (f"mixamorig:{n}" for n in ("Hips", "Spine", "Spine1", "Neck", "Head")))),
                       "mixamorig:{s}{n}",
                       ("Shoulder", "Arm", "ForeArm", "Hand", "UpLeg", "Leg", "Foot", "HandMiddle1"), ("Left", "Right")),
            "biped": (dict(zip(middle, (f"Bip001 {n}" for n in ("Pelvis", "Spine", "Spine1", "Neck", "Head")))),
                      "Bip001 {s} {n}",
                      ("Clavicle", "UpperArm", "Forearm", "Hand", "Thigh", "Calf", "Foot", "Middle1"), "LR"),
        }
        wanted = self.convert().human
        for name, (table, pattern, names, sides) in spellings.items():
            with self.subTest(name):
                table = dict(table)
                for ja, mark in zip("左右", sides):
                    for old, new in zip(sided, names):
                        table[ja + old] = pattern.format(s=mark, n=new)
                got = self.convert(self.renamed(table))
                self.assertEqual(got.human, wanted)

    def test_names_cut_off_at_fifteen_bytes(self):
        table = {}
        for ja, mark in zip("左右", ("Left", "Right")):
            table[ja + "中指１"] = (mark + "MiddleProximal")[:15]
            table[ja + "ひざ"] = (mark + "LowerLeg")[:15]
        vrm = self.convert(self.renamed(table))
        self.assertEqual(vrm.nodes[vrm.human["rightMiddleProximal"]]["name"], "RightMiddleProx")
        # Nine letters fit several bones, or are simply another word: no guess.
        prefix = cp.load_name_rules()
        for name in ("LeftI", "mixamorig:LeftF", "LeftLittleThing"):
            bones = [cp.px.PmxBone(name, "", (0, 0, 0), -1, 0, 0)]
            self.assertEqual(cp._BoneNames(bones, prefix).tables[2], {}, name)

    def test_upper_bodies(self):
        """Without 上半身2 or shoulders the tree still closes; 上半身3 alone is the chest."""
        vrm = self.convert(self.renamed({"上半身2": "胴"}))
        self.assertNotIn("chest", vrm.human)
        vrm = self.convert(self.renamed({"上半身2": "上半身3", "左肩": "左飾り", "右肩": "右飾り"}))
        self.assertEqual(vrm.nodes[vrm.human["chest"]]["name"], "上半身3")
        self.assertNotIn("leftShoulder", vrm.human)
        self.assertNotIn("upperChest", vrm.human)
        model = fx.humanoid()
        at = [b[0] for b in model.bones].index("首")
        model.bones[at] = ("首", "上半身3", *model.bones[at][2:])
        model.bones.append(("上半身3", "上半身2", (0, 15, 0), {}))
        vrm = self.convert(model)
        self.assertEqual(vrm.nodes[vrm.human["upperChest"]]["name"], "上半身3")
        # An optional name on a bone above the spine is not used.
        vrm = self.convert(self.renamed({"上半身2": "胴", "グルーブ": "chest"}))
        self.assertNotIn("chest", vrm.human)

    def thumbs(self, *shares, names=("親指０", "親指１", "親指２")):
        """Put thumb bones at shares of the palm length and return the left thumb."""
        model = fx.humanoid()
        model.bones = [b for b in model.bones if "親指" not in b[0]]
        for side, s in (("左", 1), ("右", -1)):
            x, y, z = model.position(side + "手首")
            parent = side + "手首"
            for name, share in zip(names, shares):
                model.bones.append((side + name, parent, (x, y, z - 0.9 * share), {}))
                parent = side + name
        vrm = self.convert(model)
        self.assertTrue(vrm_output_verify.verify_gltf(vrm.gltf)["summary"]["ok"])
        for name, node in vrm.human.items():
            if name.endswith("ThumbProximal"):  # the specification asks for its parent
                self.assertEqual(vrm.parent[node], vrm.human[name.replace("Proximal", "Metacarpal")])
        found = {k[9:]: vrm.nodes[v]["name"][1:] for k, v in vrm.human.items() if k.startswith("leftThumb")}
        return found, vrm

    def test_thumbs(self):
        every = {"Metacarpal": "親指０", "Proximal": "親指１", "Distal": "親指２"}
        self.assertEqual(self.thumbs(0.35, 0.72, 1.05)[0], every)
        self.assertEqual(self.report["skeleton"]["added_joints"], [])
        # No 親指０ and 親指１ out at the knuckle: the joint in the palm is added.
        found, vrm = self.thumbs(0.72, 1.05, names=("親指１", "親指２"))
        self.assertEqual(found, every)
        self.assertEqual(self.report["skeleton"]["added_joints"], ["左親指０", "右親指０"])
        wrist, palm, knuckle = (vrm.world(vrm.human["left" + n]) for n in ("Hand", "ThumbMetacarpal", "ThumbProximal"))
        self.near(palm, [(a + b) / 2 for a, b in zip(wrist, knuckle)])
        # No 親指０ and 親指１ in the palm: the names mean the first two joints.
        self.assertEqual(self.thumbs(0.35, 0.72, names=("親指１", "親指２"))[0],
                         {"Metacarpal": "親指１", "Proximal": "親指２"})
        self.assertEqual(self.thumbs(0.35, 0.72, 1.05, names=("ThumbProximal", "ThumbIntermediate", "ThumbDistal"))[0],
                         {"Metacarpal": "ThumbProximal", "Proximal": "ThumbIntermediate", "Distal": "ThumbDistal"})
        self.assertEqual(self.thumbs(0.35, 0.72, 1.05, names=("ThumbMetacarpal", "ThumbProximal", "ThumbDistal"))[0],
                         {k: "Thumb" + k for k in every})

    # -- weights -------------------------------------------------------------

    def test_weights(self):
        vrm = self.convert()
        joints = vrm.gltf["skins"][0]["joints"]
        found = self.located(vrm)
        for v, (_, _, js, ws, _) in found.items():
            self.assertAlmostEqual(sum(ws), 1.0, places=6)
            self.assertGreaterEqual(min(ws), 0)
            got = {vrm.nodes[joints[j]]["name"]: w for j, w in zip(js, ws) if w > 0}
            _, _, _, _, bones, weights, *_ = self.model.vertices[v]
            want = {}
            for b, w in zip(bones, weights):
                name = self.model.bones[b][0]
                # D bones are copies of the leg bones; nothing may stay above the hips.
                name = "下半身" if name == "センター" else name.removesuffix("D")
                if w > 0:
                    want[name] = want.get(name, 0) + w
            self.assertEqual(set(got), set(want))
            for name in want:
                self.assertAlmostEqual(got[name], want[name], places=5)
        geometry = self.report["geometry"]
        self.assertEqual((geometry["sdef_to_linear"], geometry["qdef_to_linear"]), (24, 24))

    def test_odd_weights_are_repaired_and_counted(self):
        model = fx.humanoid()
        first = model.vertices[0]
        head = model.bone("頭")
        for i, (bones, weights) in enumerate((([head, -1], [0.5, 0.5]), ([head, 0, 0, 0], [2.0, 0, 0, 0]),
                                              ([-1], [1.0]), ([head, 1], [1.25, -0.25]))):
            model.vertices[i] = (*first[:3], {1: 0, 2: 1, 4: 2}[len(bones)], bones, weights)
        vrm = self.convert(model)
        found = self.located(vrm)
        self.assertTrue(all(abs(sum(found[i][3]) - 1) < 1e-6 for i in range(4)))
        counts = self.report["geometry"]["weights"]
        self.assertEqual(
            [counts[k] for k in ("weight_on_missing_bone", "normalized", "no_weight_bound_to_hips", "negative_weight")],
            [2, 3, 1, 1])

    # -- grants, twist, IK ---------------------------------------------------

    def test_grants_become_constraints(self):
        vrm = self.convert()
        hand, elbow = vrm.human["leftHand"], vrm.human["leftLowerArm"]
        self.assertEqual(vrm.constraint("左手捩"), {"roll": {"source": hand, "rollAxis": "X", "weight": 1.0}})
        self.assertEqual(vrm.constraint("左手捩1"), {"roll": {"source": hand, "rollAxis": "X", "weight": 0.25}})
        self.assertEqual(vrm.constraint("左袖補助"), {"rotation": {"source": elbow, "weight": 0.5}})
        self.assertNotIn(vrm.by_name["左手捩"], list(vrm.up(hand)))
        self.assertNotIn("左足D", vrm.by_name)
        self.assertEqual(vrm.parent[vrm.human["leftToes"]], vrm.human["leftFoot"])
        grants = self.report["skeleton"]["grants"]
        self.assertEqual(grants["merged"]["左足D"], "左足")
        self.assertIn("左腕捩1", grants["source_never_moves"])
        self.assertIn("左目", grants["on_humanoid_bone"])

    def test_grant_bones_follow_the_t_pose(self):
        # The sleeve copies half of the elbow turn. The arm is straight, so the elbow
        # does not turn against the upper arm and the sleeve stays parallel to it.
        found = self.located(self.convert())
        for v in set(self.model.parts["左sleeve"]):
            self.assertLess(abs(found[v][0][1] - 15.6 * U), 0.6 * U)

    def test_single_link_ik_on_another_limb_becomes_an_aim(self):
        model = fx.humanoid()
        elbow = model.position("左ひじ")
        model.bones += [
            ("布", "上半身2", (1.4, 15.6, 0), {}),
            ("布先", "布", elbow, {}),
            ("布IK", "左ひじ", elbow, {"ik": ("布先", ["布"])}),
        ]
        cloth = model.box((1.4, 15.6, 0), elbow, 0.5, lambda t: (0, ["布"], [1.0]))
        model.materials[1]["faces"] = model.materials[1]["faces"] + cloth
        vrm = self.convert(model)
        aim = vrm.constraint("布")["aim"]
        self.assertEqual(aim["aimAxis"], "PositiveX")
        self.near(sub(vrm.world(aim["source"]), vrm.world(vrm.by_name["布"])), (3 * U, 0, 0))
        found = self.located(vrm)
        for v in set(cloth):
            self.assertAlmostEqual(abs(found[v][0][1] - 15.6 * U), 0.5 * U, places=5)

    # -- morphs --------------------------------------------------------------

    def test_morphs(self):
        vrm = self.convert()
        mesh = next(m for m in vrm.gltf["meshes"] if "extras" in m)
        names = mesh["extras"]["targetNames"]
        self.assertEqual(names, ["あ", "まばたき", "手の形", "まとめ", *"いうえお"])
        moved = {}
        for primitive in mesh["primitives"]:
            faces = self.model.materials[primitive["material"]]["faces"]
            order = list(dict.fromkeys(faces))
            self.assertEqual(len(primitive["targets"]), 8)
            for name, target in zip(names, primitive["targets"]):
                for v, delta in zip(order, vrm.read(target["POSITION"]), strict=True):
                    if any(delta):
                        moved.setdefault(name, {})[v] = delta
        top = min(self.model.parts["face"]) + 8
        self.near(moved["あ"][top], (0, 0.5 * U, 0.25 * U))
        self.near(moved["まとめ"][top], (0, 0.25 * U, 0.125 * U))
        self.near(moved["まとめ"][top + 1], (0, -0.5 * U, 0))
        # One unit along the A-pose arm must be one unit along X in the T pose.
        self.near(moved["手の形"][self.model.parts["左hand"][0]], (U, 0, 0))
        self.assertEqual(self.report["not_ported"]["morphs"], {"material": ["赤くなる"]})

        expressions = vrm.gltf["extensions"]["VRMC_vrm"]["expressions"]
        self.assertEqual(expressions["preset"]["aa"]["morphTargetBinds"][0]["index"], 0)
        self.assertEqual(expressions["preset"]["blink"]["morphTargetBinds"][0]["index"], 1)
        self.assertEqual(set(expressions["custom"]), set(names))

    def test_standard_morph_names_win_over_other_matches(self):
        model = fx.humanoid()
        model.morphs = [("jawOpen", 1, model.morphs[1][2]), *model.morphs[:2], ("ｳｨﾝｸ２右", 1, model.morphs[1][2])]
        vrm = self.convert(model)
        preset = vrm.gltf["extensions"]["VRMC_vrm"]["expressions"]["preset"]
        self.assertEqual(preset["aa"]["morphTargetBinds"][0]["index"], 1)
        self.assertEqual(preset["blinkRight"]["morphTargetBinds"][0]["index"], 3)

    # -- materials -----------------------------------------------------------

    def test_materials_and_textures(self):
        vrm = self.convert()
        body, limbs, face = vrm.gltf["materials"]
        self.assertTrue(body["doubleSided"])
        self.assertNotIn("doubleSided", limbs)
        # ambient 0.4 + diffuse 0.6 * 154/255, turned from sRGB into linear.
        lit = 0.4 + 0.6 * 154 / 255
        self.assertAlmostEqual(limbs["pbrMetallicRoughness"]["baseColorFactor"][0], ((lit + 0.055) / 1.055) ** 2.4, places=5)
        images = vrm.gltf["images"]
        self.assertEqual([i["mimeType"] for i in images], ["image/png", "image/png"])
        for image in images:
            view = vrm.gltf["bufferViews"][image["bufferView"]]
            self.assertEqual(vrm.data[view["byteOffset"] :][:4], b"\x89PNG")
        self.assertNotIn("baseColorTexture", limbs["pbrMetallicRoughness"])
        textures = self.report["textures"]
        self.assertEqual(textures["converted_to_png"], [{"path": "tex\\Body.BMP", "from": "bmp"}])
        self.assertEqual(textures["missing"], [{"path": "..\\..\\secret.png", "reason": "path points outside the model folder"}])

    def test_alpha_modes(self):
        def mode(alpha_rows, opacity=1.0):
            model = fx.humanoid()
            model.materials[2]["diffuse"] = (1, 1, 1, opacity)
            path = fx.save(model, self.dir / "alpha")
            rows = [b"".join(bytes((9, 9, 9, a)) for a in row) for row in alpha_rows]
            (path.parent / "TEX" / "face.png").write_bytes(fx.png(len(alpha_rows[0]), len(alpha_rows), rows))
            return cp.convert_pmx(path)[0]["materials"][2].get("alphaMode")

        self.assertIsNone(mode([[255] * 4] * 4))
        self.assertEqual(mode([[0, 0, 255, 255]] * 4), "MASK")
        self.assertEqual(mode([[128, 128, 255, 255]] * 4), "BLEND")
        self.assertEqual(mode([[255] * 4] * 4, 0.5), "BLEND")

    def test_find_texture(self):
        root = self.dir / "m"
        (root / "テクスチャ").mkdir(parents=True)
        (root / "テクスチャ" / "かお.png").write_bytes(b"x")
        (root / "肌".encode("cp932").decode("cp437")).write_bytes(b"x")
        (self.dir / "outside.png").write_bytes(b"x")
        ok = [("テクスチャ\\かお.PNG", "かお.png"), ("./テクスチャ//かお.png", "かお.png"),
              ("a/../ﾃｸｽﾁｬ/かお.png", "かお.png"), ("肌", "肌".encode("cp932").decode("cp437"))]
        for reference, name in ok:
            with self.subTest(reference):
                self.assertEqual(cp.find_texture(root, reference)[0].name, name)
        for reference in ("../outside.png", "テクスチャ/../../outside.png", "C:\\x.png", "/etc/x.png",
                          "\\\\host\\x.png", "", "no.png", "テクスチャ"):
            with self.subTest(reference):
                self.assertIsNone(cp.find_texture(root, reference)[0])

    # -- terms ---------------------------------------------------------------

    def test_terms_are_always_checked(self):
        cases = {
            None: "not_convertible",
            "はじめまして。": "needs_confirmation",
            "利用規約\n改造・再配布は禁止です。": "forbid",
            "利用規約\n他形式への変換：不可": "forbid",
            "License\nDo not modify this model. Redistribution is prohibited.": "forbid",
        }
        for terms, message in cases.items():
            with self.subTest(terms):
                folder = self.dir / f"t{len(str(terms))}"
                model = fx.humanoid(comment="")
                with self.assertRaisesRegex(cp.PmxConversionError, message):
                    cp.convert_pmx(fx.save(model, folder, terms))

    def test_terms_that_do_not_forbid_the_conversion(self):
        for text in ("改変可・再配布禁止", "VRMに変換したデータの再配布は禁止", "改造OK、再配布禁止",
                     "改変は自由ですが、商用利用は禁止", "Modification is allowed. Redistribution is prohibited."):
            self.assertIsNone(cp.PROHIBITION.search(text), text)

    def test_meta_is_strict(self):
        meta = self.convert().gltf["extensions"]["VRMC_vrm"]["meta"]
        self.assertEqual(meta["name"], "試験モデル")
        self.assertEqual(
            {k: v for k, v in meta.items() if k not in ("name", "authors", "licenseUrl", "thirdPartyLicenses")},
            {"avatarPermission": "onlyAuthor", "allowExcessivelyViolentUsage": False,
             "allowExcessivelySexualUsage": False, "commercialUsage": "personalNonProfit",
             "allowPoliticalOrReligiousUsage": False, "allowAntisocialOrHateUsage": False,
             "creditNotation": "required", "allowRedistribution": False, "modification": "prohibited"})
        self.assertIn("readme.txt (sha256 ", meta["thirdPartyLicenses"])
        self.assertIn("synthetic test model", meta["thirdPartyLicenses"])

    # -- whole file ----------------------------------------------------------

    def test_output_passes_verify_and_lint(self):
        vrm = self.convert()
        self.assertTrue(vrm_output_verify.verify_gltf(vrm.gltf)["summary"]["ok"])
        bad = [c["id"] for c in vrm_lint.lint_gltf(vrm.gltf)["checks"] if c.get("severity") == "error"]
        self.assertEqual(bad, [])

    def test_what_is_left_out_is_counted(self):
        self.convert()
        left = self.report["not_ported"]
        self.assertEqual(left["toon"], [])
        self.assertEqual(self.report["springs"]["without_weights"], ["両目"])
        self.assertEqual(left["ik"], ["左足ＩＫ", "右足ＩＫ"])

    def test_command_line(self):
        path = fx.save(fx.humanoid(), self.dir / "cli")
        out, report = self.dir / "out.vrm", self.dir / "out.json"
        run = lambda *a: subprocess.run(  # noqa: E731
            [sys.executable, "-X", "utf8", str(CORE / "himorogi_cli.py"), "pmx", *map(str, a)],
            capture_output=True, encoding="utf-8")
        done = run(path, "-o", out, "--report", report)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(report.read_text(encoding="utf-8"))["stage"], "pmx")
        glb_io.read_glb_file(out)
        (path.parent / "readme.txt").unlink()
        done = run(path, "-o", self.dir / "no.vrm")
        self.assertEqual(done.returncode, 2)
        self.assertIn("terms check", done.stderr)
        self.assertFalse((self.dir / "no.vrm").exists())
        self.assertEqual(run(path, "-o", path).returncode, 2)

    def test_both_copies_of_the_core_match(self):
        preview = REPO / "web-viewer" / "preview" / "py-core"
        for name in ("pmx_terms_gate.py", "pmx_reader.py", "image_png.py", "convert_pmx.py", "himorogi_cli.py",
                     "pmx_materials.py", "pmx_springs.py", "rules/pmx_names.json", "rules/pmx_materials.json",
                     "rules/pmx_physics.json"):
            self.assertEqual((CORE / name).read_bytes(), (preview / name).read_bytes(), name)


if __name__ == "__main__":
    unittest.main()
