"""VRM version conversion turns the model by 180 degrees and changes nothing else.

Synthetic data only. Run: python -m unittest discover -s Tests/py-core
"""

import copy
import math
import struct
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "web-viewer" / "py-core"))

import convert_orientation as co  # noqa: E402
import convert_version as cv  # noqa: E402
import glb_io  # noqa: E402
import himorogi_cli  # noqa: E402
import himorogi_pipeline as hp  # noqa: E402

FORMATS = {5120: "b", 5121: "B", 5122: "h", 5123: "H", 5126: "f"}
LIMITS = {5120: 127, 5121: 255, 5122: 32767, 5123: 65535}
SIZES = {"SCALAR": 1, "VEC3": 3, "VEC4": 4, "MAT4": 16}


class Builder:
    """Collects accessors into one GLB buffer."""

    def __init__(self):
        self.bin = bytearray()
        self.views = []
        self.accessors = []

    def view(self, raw):
        self.bin += b"\0" * (-len(self.bin) % 4)
        self.views.append({"buffer": 0, "byteOffset": len(self.bin), "byteLength": len(raw)})
        self.bin += raw
        return len(self.views) - 1

    def add(self, rows, kind, ctype=5126, normalized=False, bounds=False):
        raw = b"".join(struct.pack(f"<{len(r)}{FORMATS[ctype]}", *r) for r in rows)
        accessor = {
            "bufferView": self.view(raw),
            "componentType": ctype,
            "count": len(rows),
            "type": kind,
        }
        if normalized:
            accessor["normalized"] = True
        if bounds:
            accessor["min"] = [min(c) for c in zip(*rows)]
            accessor["max"] = [max(c) for c in zip(*rows)]
        self.accessors.append(accessor)
        return len(self.accessors) - 1


def read(gltf, data, index):
    acc = gltf["accessors"][index]
    fmt, size = FORMATS[acc["componentType"]], SIZES[acc["type"]]
    step = struct.calcsize(fmt) * size

    def rows(part, count):
        view = gltf["bufferViews"][part["bufferView"]]
        start = view.get("byteOffset", 0) + part.get("byteOffset", 0)
        return [list(struct.unpack_from(f"<{size}{fmt}", data, start + i * step)) for i in range(count)]

    out = rows(acc, acc["count"]) if "bufferView" in acc else [[0] * size for _ in range(acc["count"])]
    if "sparse" in acc:
        ind = acc["sparse"]["indices"]
        view = gltf["bufferViews"][ind["bufferView"]]
        where = struct.unpack_from(
            f"<{acc['sparse']['count']}{FORMATS[ind['componentType']]}", data, view["byteOffset"]
        )
        for i, row in zip(where, rows(acc["sparse"]["values"], acc["sparse"]["count"])):
            out[i] = row
    if acc.get("normalized"):
        limit = LIMITS[acc["componentType"]]
        out = [[max(v / limit, -1.0) for v in row] for row in out]
    return out


def mul(a, b):
    return [[sum(a[i][k] * b[k][j] for k in range(4)) for j in range(4)] for i in range(4)]


def local(node):
    if "matrix" in node:
        return [[node["matrix"][c * 4 + r] for c in range(4)] for r in range(4)]
    x, y, z, w = node.get("rotation", [0, 0, 0, 1])
    s = node.get("scale", [1, 1, 1])
    t = node.get("translation", [0, 0, 0])
    rot = [
        [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
        [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
        [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
    ]
    return [[rot[i][j] * s[j] for j in range(3)] + [t[i]] for i in range(3)] + [[0, 0, 0, 1]]


def worlds(gltf):
    out = {}

    def go(index, parent):
        out[index] = mul(parent, local(gltf["nodes"][index]))
        for child in gltf["nodes"][index].get("children", []):
            go(child, out[index])

    for root in gltf["scenes"][0]["nodes"]:
        go(root, [[float(i == j) for j in range(4)] for i in range(4)])
    return out


def posed(gltf, data, morph=0.0):
    """World positions, normals and tangents of the skinned mesh."""
    world = worlds(gltf)
    skin = gltf["skins"][0]
    ibms = read(gltf, data, skin["inverseBindMatrices"])
    mats = [
        mul(world[joint], [[ibm[c * 4 + r] for c in range(4)] for r in range(4)])
        for joint, ibm in zip(skin["joints"], ibms)
    ]
    prim = gltf["meshes"][0]["primitives"][0]
    attrs, target = prim["attributes"], prim["targets"][0]
    joints, weights = read(gltf, data, attrs["JOINTS_0"]), read(gltf, data, attrs["WEIGHTS_0"])
    out = []
    for name, w in (("POSITION", 1.0), ("NORMAL", 0.0), ("TANGENT", 0.0)):
        rows = [row[:3] for row in read(gltf, data, attrs[name])]
        if name in target:
            delta = read(gltf, data, target[name])
            rows = [[a + morph * b for a, b in zip(r, d)] for r, d in zip(rows, delta)]
        for row, js, ws in zip(rows, joints, weights):
            v = [*row, w]
            out.append(
                [
                    sum(wt * sum(mats[int(j)][i][k] * v[k] for k in range(4)) for j, wt in zip(js, ws))
                    for i in range(3)
                ]
            )
    return out


def turned(rows):
    return [[-r[0], r[1], -r[2]] for r in rows]


def avatar():
    """A small VRM 0.x avatar (faces -Z) with an uneven pose, a morph and an animation."""
    b = Builder()
    half = math.sqrt(0.5)
    pos = [[0.1, 1.0, -0.2], [-0.3, 1.2, 0.05], [0.0, 1.4, 0.4], [0.25, 0.9, 0.0]]
    prim = {
        "attributes": {
            "POSITION": b.add(pos, "VEC3", bounds=True),
            "NORMAL": b.add([[0, 0, -1], [0.6, 0, 0.8], [-1, 0, 0], [0, 1, 0]], "VEC3"),
            "TANGENT": b.add([[1, 0, 0, 1], [0.8, 0, -0.6, -1], [0, 0, 1, 1], [1, 0, 0, 1]], "VEC4"),
            "JOINTS_0": b.add([[0, 1, 0, 0], [1, 2, 0, 0], [2, 0, 0, 0], [3, 1, 0, 0]], "VEC4", 5121),
            "WEIGHTS_0": b.add([[0.5, 0.5, 0, 0], [0.25, 0.75, 0, 0], [1, 0, 0, 0], [0.5, 0.5, 0, 0]], "VEC4"),
        },
        "indices": b.add([[0], [1], [2], [0], [2], [3]], "SCALAR", 5123),
        "targets": [
            {
                "POSITION": b.add([[0.1, 0.0, 0.2], [0, 0.3, -0.1], [-0.2, 0, 0], [0, 0, 0]], "VEC3", bounds=True),
                "NORMAL": b.add([[0.1, 0, 0.1], [0, 0, 0], [0, 0.2, 0.3], [0, 0, 0]], "VEC3"),
            }
        ],
        "material": 0,
    }
    c, s = math.cos(0.4), math.sin(0.4)
    ibm = [
        [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, -1, 0, 1],
        [c, 0, -s, 0, 0, 1, 0, 0, s, 0, c, 0, 0.2, -1.1, 0.3, 1],
        [1, 0, 0, 0, 0, c, s, 0, 0, -s, c, 0, -0.1, -1.2, 0.7, 1],
        [c, s, 0, 0, -s, c, 0, 0, 0, 0, 1, 0, 0.4, -0.9, 0.1, 1],
    ]
    gltf = {
        "asset": {"version": "2.0"},
        "extensionsUsed": ["VRM"],
        "scene": 0,
        "scenes": [{"nodes": [0, 4]}],
        "nodes": [
            {"name": "Hips", "translation": [0, 1.0, 0.02], "children": [1, 2, 3]},
            {"name": "Head", "translation": [0.05, 0.4, -0.1], "rotation": [half, 0, 0, half]},
            {
                "name": "Hand_L",
                "translation": [-0.5, 0.3, 0.04],
                "rotation": [0.5, 0.5, -0.5, 0.5],
                "scale": [1, 2, 0.5],
            },
            {"name": "Hand_R", "matrix": [c, 0, -s, 0, 0, 1, 0, 0, s, 0, c, 0, 0.5, 0.3, 0.04, 1]},
            {"name": "Body", "mesh": 0, "skin": 0},
        ],
        "meshes": [{"name": "Body", "primitives": [prim]}],
        "skins": [{"joints": [0, 1, 2, 3], "inverseBindMatrices": b.add(ibm, "MAT4")}],
        "materials": [{"name": "Skin"}],
        "animations": [
            {
                "samplers": [
                    {
                        "input": b.add([[0.0], [1.0]], "SCALAR", bounds=True),
                        "output": b.add([[0, 1, 0.02], [0.3, 1, -0.4]], "VEC3"),
                    },
                    {"input": 0, "output": b.add([[0, 0, 0, 1], [half, 0, 0, half]], "VEC4")},
                ],
                "channels": [
                    {"sampler": 0, "target": {"node": 0, "path": "translation"}},
                    {"sampler": 1, "target": {"node": 1, "path": "rotation"}},
                ],
            }
        ],
        "extensions": {
            "VRM": {
                "specVersion": "0.0",
                "meta": {"title": "t", "author": "a"},
                "humanoid": {
                    "humanBones": [
                        {"bone": "hips", "node": 0},
                        {"bone": "head", "node": 1},
                        {"bone": "leftHand", "node": 2},
                        {"bone": "rightHand", "node": 3},
                    ]
                },
                "firstPerson": {
                    "firstPersonBone": 1,
                    "firstPersonBoneOffset": {"x": 0.01, "y": 0.06, "z": 0.03},
                },
                "secondaryAnimation": {
                    "boneGroups": [
                        {
                            "bones": [1],
                            "gravityDir": {"x": 0.1, "y": -1, "z": 0.2},
                            "gravityPower": 1,
                            "stiffiness": 1,
                            "dragForce": 0.4,
                            "hitRadius": 0.02,
                            "colliderGroups": [0],
                        }
                    ],
                    "colliderGroups": [
                        {"node": 1, "colliders": [{"offset": {"x": 0.03, "y": 0.05, "z": 0.04}, "radius": 0.1}]}
                    ],
                },
            }
        },
    }
    gltf["animations"][0]["samplers"][1]["input"] = gltf["animations"][0]["samplers"][0]["input"]
    gltf["accessors"], gltf["bufferViews"] = b.accessors, b.views
    gltf["buffers"] = [{"byteLength": len(b.bin)}]
    return gltf, bytes(b.bin)


class Case(unittest.TestCase):
    def assertRows(self, got, want, places=6):
        self.assertEqual(len(got), len(want))
        for a, b in zip(got, want):
            self.assertEqual(len(a), len(b))
            for x, y in zip(a, b):
                self.assertAlmostEqual(x, y, places=places)


class WholeModel(Case):
    def setUp(self):
        self.src, self.src_bin = avatar()
        self.keep = copy.deepcopy(self.src)
        self.out, self.out_bin, self.report = cv.convert_version_with_bin(self.src, self.src_bin, "1.0")

    def test_reported_and_input_untouched(self):
        self.assertEqual(self.report["orientation"]["status"], "rotated")
        self.assertEqual(self.report["summary"]["orientation"], "rotated")
        self.assertEqual(self.src, self.keep)

    def test_posed_shape_is_the_old_one_after_a_half_turn(self):
        for morph in (0.0, 0.7):
            before = posed(self.src, self.src_bin, morph)
            self.assertRows(posed(self.out, self.out_bin, morph), turned(before))
        self.assertGreater(max(abs(r[0]) for r in before), 0.1)

    def test_distances_between_vertices_are_equal(self):
        count = 4
        a, b = posed(self.src, self.src_bin)[:count], posed(self.out, self.out_bin)[:count]
        for i in range(count):
            for j in range(i):
                self.assertAlmostEqual(math.dist(a[i], a[j]), math.dist(b[i], b[j]), places=6)

    def test_bones_turn_and_keep_side_and_name(self):
        before, after = worlds(self.src), worlds(self.out)
        for index in before:
            self.assertRows(
                [[after[index][i][3] for i in range(3)]], turned([[before[index][i][3] for i in range(3)]])
            )
        self.assertEqual([n["name"] for n in self.out["nodes"]], [n["name"] for n in self.src["nodes"]])
        bones = self.out["extensions"]["VRMC_vrm"]["humanoid"]["humanBones"]
        self.assertEqual({k: v["node"] for k, v in bones.items()}, {"hips": 0, "head": 1, "leftHand": 2, "rightHand": 3})
        # VRM 1.0 faces +Z, so its left hand is on +X.
        self.assertGreater(after[2][0][3], 0)
        self.assertLess(after[3][0][3], 0)

    def test_topology_weights_and_tangent_handedness_are_equal(self):
        a, b = self.src["meshes"][0]["primitives"][0], self.out["meshes"][0]["primitives"][0]
        for old, new in [
            (a["indices"], b["indices"]),
            (a["attributes"]["JOINTS_0"], b["attributes"]["JOINTS_0"]),
            (a["attributes"]["WEIGHTS_0"], b["attributes"]["WEIGHTS_0"]),
        ]:
            self.assertEqual(read(self.src, self.src_bin, old), read(self.out, self.out_bin, new))
        w = [r[3] for r in read(self.out, self.out_bin, b["attributes"]["TANGENT"])]
        self.assertEqual(w, [1, -1, 1, 1])

    def test_bounds_match_the_values(self):
        for index, accessor in enumerate(self.out["accessors"]):
            if "min" in accessor:
                columns = list(zip(*read(self.out, self.out_bin, index)))
                self.assertRows([accessor["min"]], [[min(c) for c in columns]])
                self.assertRows([accessor["max"]], [[max(c) for c in columns]])

    def test_animation_drives_the_turned_pose(self):
        for time in (0, 1):
            poses = []
            for gltf, data in ((self.src, self.src_bin), (self.out, self.out_bin)):
                gltf = copy.deepcopy(gltf)
                for channel in gltf["animations"][0]["channels"]:
                    sampler = gltf["animations"][0]["samplers"][channel["sampler"]]
                    node = gltf["nodes"][channel["target"]["node"]]
                    node[channel["target"]["path"]] = read(gltf, data, sampler["output"])[time]
                poses.append(posed(gltf, data))
            self.assertRows(poses[1], turned(poses[0]))

    def test_vectors_of_the_vrm_extension(self):
        spring = self.out["extensions"]["VRMC_springBone"]
        self.assertRows([spring["colliders"][0]["shape"]["sphere"]["offset"]], [[-0.03, 0.05, 0.04]])
        self.assertRows([spring["springs"][0]["joints"][0]["gravityDir"]], [[-0.1, -1, 0.2]])
        offset = self.out["extensions"]["VRMC_vrm"]["lookAt"]["offsetFromHeadBone"]
        self.assertRows([offset], [[-0.01, 0.06, 0.03]])

    def test_going_back_gives_the_same_bytes(self):
        back, back_bin, _ = cv.convert_version_with_bin(self.out, self.out_bin, "0.x")
        self.assertEqual(back_bin, self.src_bin)
        self.assertEqual(back["nodes"], self.src["nodes"])
        self.assertEqual(back["accessors"], self.src["accessors"])
        old = self.src["extensions"]["VRM"]["secondaryAnimation"]
        new = back["extensions"]["VRM"]["secondaryAnimation"]
        self.assertEqual(new["colliderGroups"][0]["colliders"], old["colliderGroups"][0]["colliders"])
        self.assertEqual(new["boneGroups"][0]["gravityDir"], old["boneGroups"][0]["gravityDir"])


class WithoutBytes(Case):
    def test_json_only_keeps_the_direction_and_says_why(self):
        src, _ = avatar()
        out, report = cv.convert_version(src, "1.0")
        self.assertEqual(report["orientation"]["status"], "not_rotated")
        self.assertEqual(report["orientation"]["reason"], "binary_data_unavailable")
        for key in ("nodes", "accessors", "meshes", "skins"):
            self.assertEqual(out[key], src[key])
        # The vectors stay with the unturned model: (-x, y, z) turned back.
        spring = out["extensions"]["VRMC_springBone"]
        self.assertRows([spring["colliders"][0]["shape"]["sphere"]["offset"]], [[0.03, 0.05, -0.04]])
        self.assertRows([spring["springs"][0]["joints"][0]["gravityDir"]], [[0.1, -1, -0.2]])

    def test_compressed_geometry_is_left_alone(self):
        src, data = avatar()
        src["extensionsUsed"].append("KHR_draco_mesh_compression")
        out, out_bin, record = co.rotate_y180(src, data)
        self.assertEqual((record["status"], record["reason"]), ("not_rotated", "unsupported_extension"))
        self.assertEqual((out, out_bin), (src, data))


class StorageForms(Case):
    """Every way glTF can store a position ends up as the same turned value."""

    def turn(self, build):
        b = Builder()
        index = build(b)
        gltf = {
            "asset": {"version": "2.0"},
            "meshes": [{"primitives": [{"attributes": {"POSITION": index}}]}],
            "accessors": b.accessors,
            "bufferViews": b.views,
            "buffers": [{"byteLength": len(b.bin)}],
        }
        before = read(gltf, bytes(b.bin), index)
        out, data, record = co.rotate_y180(gltf, bytes(b.bin))
        self.assertEqual(record["status"], "rotated")
        self.assertEqual(out["buffers"][0]["byteLength"], len(data))
        after = read(out, data, out["meshes"][0]["primitives"][0]["attributes"]["POSITION"])
        self.assertRows(after, turned(before), places=5)
        return record

    def test_signed_normalized(self):
        rows = [[-128, 5, 127], [-127, -128, 3]]
        self.assertEqual(self.turn(lambda b: b.add(rows, "VEC3", 5120, True))["accessors_rewritten_as_float"], 0)

    def test_signed_integer_with_and_without_the_lowest_value(self):
        self.assertEqual(self.turn(lambda b: b.add([[7, 1, -9]], "VEC3", 5122))["accessors_rewritten_as_float"], 0)
        self.assertEqual(self.turn(lambda b: b.add([[-32768, 1, 9]], "VEC3", 5122))["accessors_rewritten_as_float"], 1)

    def test_unsigned_values_become_float(self):
        self.assertEqual(self.turn(lambda b: b.add([[255, 128, 0]], "VEC3", 5121, True))["accessors_rewritten_as_float"], 1)

    def test_sparse(self):
        def build(b):
            index = b.add([[1, 2, 3], [4, 5, 6]], "VEC3")
            b.accessors[index]["sparse"] = {
                "count": 1,
                "indices": {"bufferView": b.view(struct.pack("<H", 1)), "componentType": 5123},
                "values": {"bufferView": b.view(struct.pack("<3f", 7, 8, 9))},
            }
            return index

        self.turn(build)

    def test_accessor_used_twice_turns_once(self):
        b = Builder()
        index = b.add([[1, 2, 3]], "VEC3")
        gltf = {
            "meshes": [{"primitives": [{"attributes": {"POSITION": index}}, {"attributes": {"POSITION": index}}]}],
            "accessors": b.accessors,
            "bufferViews": b.views,
            "buffers": [{"byteLength": len(b.bin)}],
        }
        out, data, _ = co.rotate_y180(gltf, bytes(b.bin))
        self.assertEqual(read(out, data, index), [[-1, 2, -3]])

    def test_accessor_also_used_as_custom_data_is_copied(self):
        b = Builder()
        index = b.add([[1, 2, 3]], "VEC3")
        gltf = {
            "meshes": [{"primitives": [{"attributes": {"POSITION": index, "_REST": index}}]}],
            "accessors": b.accessors,
            "bufferViews": b.views,
            "buffers": [{"byteLength": len(b.bin)}],
        }
        out, data, _ = co.rotate_y180(gltf, bytes(b.bin))
        attrs = out["meshes"][0]["primitives"][0]["attributes"]
        self.assertEqual(read(out, data, attrs["_REST"]), [[1, 2, 3]])
        self.assertEqual(read(out, data, attrs["POSITION"]), [[-1, 2, -3]])

    def test_camera_keeps_looking_at_the_same_side_of_the_model(self):
        gltf = {"scenes": [{"nodes": [0]}], "nodes": [{"name": "Eye", "camera": 0, "translation": [0, 1, -2]}], "cameras": [{}]}
        out, _, record = co.rotate_y180(gltf)
        self.assertEqual(record["cameras_and_lights_moved"], 1)
        holder = next(i for i, n in enumerate(out["nodes"]) if "camera" in n)
        old, new = worlds(gltf)[0], worlds(out)[holder]
        for column in (2, 3):  # viewing axis and position
            self.assertRows([[new[i][column] for i in range(3)]], turned([[old[i][column] for i in range(3)]]))


class Files(Case):
    """The CLI and the pipeline write the turned bytes into the GLB."""

    def test_cli_and_pipeline(self):
        src, data = avatar()
        want = turned(posed(src, data))
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "in.vrm"
            glb_io.write_glb_file(source, src, data)
            by_cli, by_pipeline = Path(tmp) / "cli.vrm", Path(tmp) / "pipe.vrm"
            self.assertEqual(himorogi_cli.main(["version", str(source), "-o", str(by_cli), "--to", "1.0"]), 0)
            preset = {"name": "v", "stages": [{"stage": "version", "options": {"target_version": "1.0"}}]}
            report = hp.run_pipeline_file(source, by_pipeline, preset=preset)
            self.assertEqual(report["status"], "ok")
            for path in (by_cli, by_pipeline):
                doc = glb_io.read_glb_file(path)
                self.assertRows(posed(doc.gltf, doc.bin_chunk), want)


if __name__ == "__main__":
    unittest.main()
