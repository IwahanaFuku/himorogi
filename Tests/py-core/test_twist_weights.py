"""The twist stage moves skin weights inside a GLB, and leaves alone what it cannot read.

Synthetic data only, and skinning written here, apart from the core.
Run: python -m unittest discover -s Tests/py-core
"""

import copy
import json
import math
import struct
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "web-viewer" / "py-core"))

import convert_twist as ct  # noqa: E402
import glb_io  # noqa: E402
import himorogi_cli as cli  # noqa: E402
import himorogi_pipeline as hp  # noqa: E402
import vrm_output_verify as vov  # noqa: E402

UBYTE, USHORT, FLOAT = 5121, 5123, 5126
FMT = {UBYTE: "B", USHORT: "H", FLOAT: "f"}
FULL = {UBYTE: 255, USHORT: 65535}
PRESET = {"stages": [{"stage": "twist", "options": {}}]}
UPPER, LOWER, HAND, THUMB, OTHER = range(5)
ELBOW, WRIST = 0.3, 0.5
RINGS = [0.25, 0.32, 0.35, 0.38, 0.41, 0.44, 0.47, 0.49, 0.505, 0.52]
SEGMENTS = 8


# --- a small right-handed linear algebra kit -------------------------------


def q_mul(a, b):
    ax, ay, az, aw = a
    bx, by, bz, bw = b
    return (
        aw * bx + ax * bw + ay * bz - az * by,
        aw * by - ax * bz + ay * bw + az * bx,
        aw * bz + ax * by - ay * bx + az * bw,
        aw * bw - ax * bx - ay * by - az * bz,
    )


def q_inv(q):
    return (-q[0], -q[1], -q[2], q[3])


def q_axis(axis, degrees):
    half = math.radians(degrees) / 2
    return (*(math.sin(half) * a for a in axis), math.cos(half))


def q_rotate(q, v):
    return q_mul(q_mul(q, (*v, 0.0)), q_inv(q))[:3]


def slerp(a, b, t):
    dot = sum(x * y for x, y in zip(a, b))
    if dot < 0:
        b, dot = tuple(-x for x in b), -dot
    if dot > 1 - 1e-12:
        return a
    angle = math.acos(dot)
    p, q = math.sin((1 - t) * angle) / math.sin(angle), math.sin(t * angle) / math.sin(angle)
    return tuple(p * x + q * y for x, y in zip(a, b))


def roll_target(rest_s, now_s, rest_d, axis, weight):
    """The Roll constraint as the VRMC_node_constraint-1.0 specification writes it."""
    in_parent = q_mul(q_mul(rest_s, q_mul(q_inv(rest_s), now_s)), q_inv(rest_s))
    in_target = q_mul(q_mul(q_inv(rest_d), in_parent), rest_d)
    to = q_rotate(in_target, axis)
    cross = (
        axis[1] * to[2] - axis[2] * to[1],
        axis[2] * to[0] - axis[0] * to[2],
        axis[0] * to[1] - axis[1] * to[0],
    )
    swing = (*cross, 1 + sum(a * b for a, b in zip(axis, to)))
    norm = math.sqrt(sum(v * v for v in swing))
    swing = tuple(v / norm for v in swing)
    return slerp(rest_d, q_mul(rest_d, q_mul(q_inv(swing), in_target)), weight)


# --- fixture ----------------------------------------------------------------


class Builder:
    def __init__(self):
        self.bin = bytearray()
        self.views, self.accessors = [], []

    def view(self, raw, **extra):
        self.bin.extend(b"\0" * (-len(self.bin) % 4))
        self.views.append({"buffer": 0, "byteOffset": len(self.bin), "byteLength": len(raw), **extra})
        self.bin.extend(raw)
        return len(self.views) - 1

    def add(self, rows, ctype, kind, **extra):
        raw = b"".join(struct.pack(f"<{len(r)}{FMT[ctype]}", *r) for r in rows)
        self.accessors.append(
            {"bufferView": self.view(raw), "componentType": ctype, "count": len(rows), "type": kind, **extra}
        )
        return len(self.accessors) - 1


def arm_vertices():
    """A tube along +X from the upper arm to the hand, as (positions, weights)."""
    positions, weights = [], []
    for x in RINGS:
        if x < ELBOW:
            influence = {UPPER: 0.8, LOWER: 0.2}
        elif x < 0.48:
            influence = {LOWER: 1.0}
        elif x < 0.51:
            influence = {LOWER: 0.6, HAND: 0.25, THUMB: 0.15}
        else:
            influence = {HAND: 0.7, THUMB: 0.3}
        for i in range(SEGMENTS):
            angle = 2 * math.pi * i / SEGMENTS
            positions.append((x, 1.0 + 0.03 * math.cos(angle), 0.03 * math.sin(angle)))
            weights.append(dict(influence))
    return positions, weights


def rows_of(weights, slots, ctype):
    joints, values = [], []
    for influence in weights:
        pairs = sorted(influence.items(), key=lambda p: -p[1])
        js = [j for j, _ in pairs] + [0] * (slots - len(pairs))
        ws = [w for _, w in pairs] + [0.0] * (slots - len(pairs))
        if ctype != FLOAT:
            ws = [round(w * FULL[ctype]) for w in ws]
            ws[0] += FULL[ctype] - sum(ws)
        joints.append(tuple(js))
        values.append(tuple(ws))
    return joints, values


def arm(joint_type=UBYTE, weight_type=FLOAT, slots=4, weights=None, vrm="1.0"):
    """Return ``(gltf, bin, builder)`` for one left arm with one skin."""
    b = Builder()
    positions, default = arm_vertices()
    joints, values = rows_of(weights or default, slots, weight_type)
    attributes = {"POSITION": b.add(positions, FLOAT, "VEC3")}
    normalized = {} if weight_type == FLOAT else {"normalized": True}
    for s in range(slots // 4):
        cut = slice(s * 4, s * 4 + 4)
        attributes[f"JOINTS_{s}"] = b.add([r[cut] for r in joints], joint_type, "VEC4")
        attributes[f"WEIGHTS_{s}"] = b.add([r[cut] for r in values], weight_type, "VEC4", **normalized)
    places = [(0.1, 1.0, 0.0), (ELBOW, 1.0, 0.0), (WRIST, 1.0, 0.0), (0.52, 1.0, 0.02), (0.0, 1.0, 0.0)]
    ibms = [(1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, -x, -y, -z, 1) for x, y, z in places]
    ibm = b.add([tuple(map(float, m)) for m in ibms], FLOAT, "MAT4")
    bones = {"leftUpperArm": 0, "leftLowerArm": 1, "leftHand": 2}
    if vrm == "1.0":
        extensions = {"VRMC_vrm": {"specVersion": "1.0", "humanoid": {
            "humanBones": {k: {"node": v} for k, v in bones.items()}}}}
    else:
        extensions = {"VRM": {"humanoid": {"humanBones": [{"bone": k, "node": v} for k, v in bones.items()]}}}
    gltf = {
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0, 4, 5]}],
        "nodes": [
            {"name": "UpperArmL", "translation": [0.1, 1.0, 0.0], "children": [1]},
            {"name": "LowerArmL", "translation": [0.2, 0.0, 0.0], "children": [2]},
            {"name": "HandL", "translation": [0.2, 0.0, 0.0], "children": [3]},
            {"name": "ThumbL", "translation": [0.02, 0.0, 0.02]},
            {"name": "Other", "translation": [0.0, 1.0, 0.0]},
            {"name": "Body", "mesh": 0, "skin": 0},
        ],
        "meshes": [{"primitives": [{"attributes": attributes}]}],
        "skins": [{"joints": [0, 1, 2, 3, 4], "inverseBindMatrices": ibm}],
        "extensionsUsed": list(extensions),
        "extensions": extensions,
    }
    return finish(gltf, b)


def finish(gltf, b):
    gltf["accessors"], gltf["bufferViews"] = b.accessors, b.views
    gltf["buffers"] = [{"byteLength": len(b.bin)}]
    return gltf, bytes(b.bin), b


def read(gltf, data, index):
    acc = gltf["accessors"][index]
    size = {"VEC3": 3, "VEC4": 4, "MAT4": 16}[acc["type"]]
    fmt = f"<{size}{FMT[acc['componentType']]}"
    view = gltf["bufferViews"][acc["bufferView"]]
    stride = view.get("byteStride") or struct.calcsize(fmt)
    start = view.get("byteOffset", 0) + acc.get("byteOffset", 0)
    rows = [list(struct.unpack_from(fmt, data, start + i * stride)) for i in range(acc["count"])]
    if acc.get("sparse"):
        sp = acc["sparse"]
        i_view, v_view = (gltf["bufferViews"][sp[k]["bufferView"]] for k in ("indices", "values"))
        for i in range(sp["count"]):
            at = struct.unpack_from("<H", data, i_view["byteOffset"] + 2 * i)[0]
            rows[at] = list(struct.unpack_from(fmt, data, v_view["byteOffset"] + struct.calcsize(fmt) * i))
    if acc.get("normalized"):
        rows = [[v / FULL[acc["componentType"]] for v in row] for row in rows]
    return rows


def skinned(gltf, data, turn=None, constraints=True, mesh=0, primitive=0):
    """Vertex positions after giving nodes in ``turn`` an extra parent-space rotation."""
    nodes = gltf["nodes"]
    rest = [tuple(n.get("rotation", (0.0, 0.0, 0.0, 1.0))) for n in nodes]
    now = list(rest)
    for index, q in (turn or {}).items():
        now[index] = q_mul(q, rest[index])
    if constraints:
        for i, n in enumerate(nodes):
            c = n.get("extensions", {}).get("VRMC_node_constraint", {}).get("constraint", {})
            if "roll" in c:
                r = c["roll"]
                axis = {"X": (1, 0, 0), "Y": (0, 1, 0), "Z": (0, 0, 1)}[r["rollAxis"]]
                now[i] = roll_target(rest[r["source"]], now[r["source"]], rest[i], axis, r["weight"])
    parent = {c: i for i, n in enumerate(nodes) for c in n.get("children", [])}

    def world(i, p):
        while i is not None:
            p = q_rotate(now[i], p)
            p = tuple(a + b for a, b in zip(p, nodes[i].get("translation", (0, 0, 0))))
            i = parent.get(i)
        return p

    node = next(n for n in nodes if n.get("mesh") == mesh)
    skin = gltf["skins"][node["skin"]]
    ibms = read(gltf, data, skin["inverseBindMatrices"])
    attrs = gltf["meshes"][mesh]["primitives"][primitive]["attributes"]
    points = read(gltf, data, attrs["POSITION"])
    sets = [k[7:] for k in attrs if k.startswith("JOINTS_")]
    joints = [sum(r, []) for r in zip(*(read(gltf, data, attrs[f"JOINTS_{s}"]) for s in sets))]
    weights = [sum(r, []) for r in zip(*(read(gltf, data, attrs[f"WEIGHTS_{s}"]) for s in sets))]
    out = []
    for p, js, ws in zip(points, joints, weights):
        total = [0.0, 0.0, 0.0]
        for j, w in zip(js, ws):
            if w:
                m = ibms[j]
                local = [sum(m[c * 4 + r] * v for c, v in enumerate((*p, 1.0))) for r in range(3)]
                total = [a + w * b for a, b in zip(total, world(skin["joints"][j], local))]
        out.append(total)
    return out


def distance(a, b):
    return max(math.dist(p, q) for p, q in zip(a, b))


def radii(points):
    """Smallest distance from the arm axis in each ring, relative to the rest pose."""
    values = [math.hypot(p[1] - 1.0, p[2]) / 0.03 for p in points]
    return [min(values[i : i + SEGMENTS]) for i in range(0, len(values), SEGMENTS)]


ROLL = {HAND: q_axis((1, 0, 0), 150)}
BEND = {HAND: q_axis((0, 0, 1), 60)}


class Weights(unittest.TestCase):
    def check(self, gltf, data, tolerance=2e-6, **where):
        before = copy.deepcopy(gltf)
        out, out_bin, report = ct.generate_twist_bones_with_bin(gltf, data)
        self.assertEqual(gltf, before)
        self.assertNotIn("not_applied", report)
        self.assertTrue(vov.verify_gltf(out)["summary"]["ok"])
        glb_io.build_glb(out, out_bin)
        rest = skinned(gltf, data, **where)
        self.assertLess(distance(skinned(out, out_bin, **where), rest), tolerance)
        self.assertLess(distance(skinned(out, out_bin, BEND, **where), skinned(gltf, data, BEND, **where)), tolerance)
        self.assertLess(
            distance(skinned(out, out_bin, ROLL, constraints=False, **where), skinned(gltf, data, ROLL, **where)),
            tolerance,
        )
        self.assertLess(min(radii(skinned(gltf, data, ROLL, **where))), 0.5)
        self.assertGreater(min(radii(skinned(out, out_bin, ROLL, **where))), 0.88)
        return out, out_bin, report

    def test_glb_weights_joints_and_bind_matrices(self):
        gltf, data, _ = arm()
        out, out_bin, report = self.check(gltf, data)
        self.assertEqual(report["summary"]["joint_count_before"], 5)
        self.assertEqual(report["summary"]["joint_count_after"], 7)
        self.assertEqual(out["skins"][0]["joints"], [0, 1, 2, 3, 4, 6, 7])
        self.assertEqual(out["accessors"][out["skins"][0]["inverseBindMatrices"]]["count"], 7)
        self.assertEqual(out["nodes"][1]["children"], [2, 6, 7])
        self.assertEqual(len(out["accessors"]), len(gltf["accessors"]))
        self.assertGreater(report["summary"]["redistributed_vertices"], 0)

    def test_vertices_outside_the_forearm_keep_their_bytes(self):
        gltf, data, b = arm()
        _, out_bin, _ = ct.generate_twist_bones_with_bin(gltf, data)
        for index, size in ((1, 4), (2, 16)):
            start = b.views[index]["byteOffset"]
            for ring in (0, len(RINGS) - 1):
                at = start + ring * SEGMENTS * size
                self.assertEqual(out_bin[at : at + SEGMENTS * size], data[at : at + SEGMENTS * size])

    def test_component_types(self):
        for joint_type in (UBYTE, USHORT):
            for weight_type, tolerance in ((FLOAT, 2e-6), (UBYTE, 2e-6), (USHORT, 2e-6)):
                with self.subTest(joints=joint_type, weights=weight_type):
                    gltf, data, _ = arm(joint_type, weight_type)
                    out, out_bin, _ = self.check(gltf, data, tolerance)
                    attrs = out["meshes"][0]["primitives"][0]["attributes"]
                    self.assertEqual(out["accessors"][attrs["JOINTS_0"]]["componentType"], joint_type)
                    self.assertEqual(out["accessors"][attrs["WEIGHTS_0"]]["componentType"], weight_type)
                    for row in read(out, out_bin, attrs["WEIGHTS_0"]):
                        self.assertAlmostEqual(sum(row), 1.0, places=6)

    def test_joint_numbers_that_no_longer_fit_a_byte(self):
        gltf, data, b = arm()
        skin = gltf["skins"][0]
        rows = read(gltf, data, skin["inverseBindMatrices"])
        b.bin = bytearray(data)
        for i in range(251):
            skin["joints"].append(len(gltf["nodes"]))
            gltf["nodes"].append({"name": f"extra{i}"})
            rows.append(rows[OTHER])
        skin["inverseBindMatrices"] = b.add(rows, FLOAT, "MAT4")
        out, _, report = self.check(*finish(gltf, b)[:2])
        self.assertEqual(report["summary"]["joint_count_after"], 258)
        attrs = out["meshes"][0]["primitives"][0]["attributes"]
        self.assertEqual(out["accessors"][attrs["JOINTS_0"]]["componentType"], USHORT)

    def test_more_than_four_influences(self):
        _, weights = arm_vertices()
        for influence in weights[SEGMENTS * 5 : SEGMENTS * 8]:
            for joint in influence:
                influence[joint] *= 0.8
            influence[OTHER] = 0.1
            influence[UPPER] = 0.1
        gltf, data, _ = arm(slots=8, weights=weights)
        out, out_bin, report = ct.generate_twist_bones_with_bin(gltf, data)
        self.assertEqual(report["weight_redistribution"]["truncated_to_4_influences"], 0)
        self.assertLess(distance(skinned(out, out_bin), skinned(gltf, data)), 2e-6)
        attrs = out["meshes"][0]["primitives"][0]["attributes"]
        self.assertTrue(any(sum(row) > 0 for row in read(out, out_bin, attrs["WEIGHTS_1"])))

    def test_full_vertex_keeps_every_other_influence(self):
        _, weights = arm_vertices()
        ring = range(SEGMENTS * 3, SEGMENTS * 4)
        for v in ring:
            weights[v] = {LOWER: 0.7, UPPER: 0.12, THUMB: 0.1, OTHER: 0.08}
        gltf, data, _ = arm(weights=weights)
        out, out_bin, report = ct.generate_twist_bones_with_bin(gltf, data)
        self.assertEqual(report["weight_redistribution"]["truncated_to_4_influences"], SEGMENTS)
        attrs = out["meshes"][0]["primitives"][0]["attributes"]
        joints, values = read(out, out_bin, attrs["JOINTS_0"]), read(out, out_bin, attrs["WEIGHTS_0"])
        for v in ring:
            kept = dict(zip(joints[v], values[v]))
            for joint in (UPPER, THUMB, OTHER):
                self.assertAlmostEqual(kept[joint], weights[v][joint], places=6)

    def test_primitives_sharing_one_vertex_buffer_are_counted_once(self):
        gltf, data, b = arm()
        prims = gltf["meshes"][0]["primitives"]
        prims.append(copy.deepcopy(prims[0]))
        out, out_bin, report = self.check(gltf, data, primitive=1)
        self.assertEqual(report["weight_redistribution"]["total_vertices_inspected"], len(RINGS) * SEGMENTS)
        self.assertEqual(out["meshes"][0]["primitives"][0], out["meshes"][0]["primitives"][1])

    def test_accessors_shared_with_another_skin_are_copied(self):
        gltf, data, _ = arm()
        gltf["nodes"].append({"name": "Copy", "mesh": 1, "skin": 1})
        gltf["scenes"][0]["nodes"].append(6)
        gltf["meshes"].append(copy.deepcopy(gltf["meshes"][0]))
        # Same accessors, but here joint 1 is a bone away from the arm.
        gltf["skins"].append({"joints": [0, 4, 2, 3, 4], "inverseBindMatrices": 3})
        before = skinned(gltf, data, ROLL, mesh=1)
        out, out_bin, _ = self.check(gltf, data)
        self.assertEqual(skinned(out, out_bin, ROLL, mesh=1), before)
        self.assertEqual(out["skins"][1], gltf["skins"][1])
        self.assertEqual(out_bin[: len(data)], data)

    def test_every_skin_with_the_arm_is_changed(self):
        gltf, data, _ = arm()
        gltf["nodes"].append({"name": "Sleeve", "mesh": 1, "skin": 1})
        gltf["scenes"][0]["nodes"].append(6)
        gltf["meshes"].append(copy.deepcopy(gltf["meshes"][0]))
        gltf["skins"].append(copy.deepcopy(gltf["skins"][0]))
        out, out_bin, report = self.check(gltf, data, mesh=0)
        self.assertGreater(min(radii(skinned(out, out_bin, ROLL, mesh=1))), 0.88)
        self.assertEqual([s["joint_count_after"] for s in report["skins"]], [7, 7])
        self.assertEqual(report["summary"]["bones_added"], 2)

    def test_interleaved_attributes(self):
        gltf, data, b = arm()
        attrs = gltf["meshes"][0]["primitives"][0]["attributes"]
        old = [(attrs[n], s) for n, s in (("POSITION", 12), ("JOINTS_0", 4), ("WEIGHTS_0", 16))]
        count = len(RINGS) * SEGMENTS
        raw = b"".join(
            data[b.views[a]["byteOffset"] + i * s :][:s] for i in range(count) for a, s in old
        )
        view, offset = b.view(raw, byteStride=32), 0
        for index, size in old:
            b.accessors[index].update(bufferView=view, byteOffset=offset)
            offset += size
        gltf, data, _ = finish(gltf, b)
        out, _, _ = self.check(gltf, data)
        self.assertEqual(out["meshes"], gltf["meshes"])
        self.assertEqual(out["accessors"][old[1][0]]["bufferView"], view)

    def test_sparse_weights(self):
        gltf, data, b = arm()
        attrs = gltf["meshes"][0]["primitives"][0]["attributes"]
        row = struct.pack("<4f", 0.5, 0.3, 0.2, 0.0)
        at = SEGMENTS * 7
        indices = b.view(struct.pack("<H", at))
        b.accessors[attrs["WEIGHTS_0"]]["sparse"] = {
            "count": 1,
            "indices": {"bufferView": indices, "componentType": USHORT},
            "values": {"bufferView": b.view(row)},
        }
        gltf, data, _ = finish(gltf, b)
        out, _, _ = self.check(gltf, data)
        self.assertNotIn("sparse", out["accessors"][attrs["WEIGHTS_0"]])

    def test_tilted_forearm_with_rotated_bones(self):
        # The bones point 30 degrees off every axis; the constraint axis must follow the arm.
        gltf, data, b = arm()
        turn = q_axis((0, 0, 1), 30)
        back = q_inv(turn)
        hand = q_axis((0, 1, 0), 40)
        gltf["nodes"][1]["rotation"] = list(turn)
        gltf["nodes"][2]["translation"] = list(q_rotate(back, (0.2, 0.0, 0.0)))
        gltf["nodes"][2]["rotation"] = list(q_mul(back, hand))
        gltf["nodes"][3]["translation"] = list(q_rotate(q_inv(hand), (0.02, 0.0, 0.02)))
        rotations = {1: turn, 2: hand, 3: hand}
        places = [(0.1, 1.0, 0.0), (ELBOW, 1.0, 0.0), (WRIST, 1.0, 0.0), (0.52, 1.0, 0.02), (0.0, 1.0, 0.0)]
        ibms = []
        for i, place in enumerate(places):
            q = q_inv(rotations.get(i, (0.0, 0.0, 0.0, 1.0)))
            columns = [q_rotate(q, axis) for axis in ((1, 0, 0), (0, 1, 0), (0, 0, 1))]
            moved = q_rotate(q, tuple(-v for v in place))
            ibms.append((*columns[0], 0.0, *columns[1], 0.0, *columns[2], 0.0, *moved, 1.0))
        gltf["skins"][0]["inverseBindMatrices"] = b.add(ibms, FLOAT, "MAT4")
        gltf, data, _ = finish(gltf, b)
        out, out_bin, report = ct.generate_twist_bones_with_bin(gltf, data)
        self.assertLess(distance(skinned(out, out_bin), skinned(gltf, data)), 2e-6)
        roll = {HAND: q_axis(q_rotate(back, (1, 0, 0)), 150)}  # Around the arm, in LowerArm's space.
        self.assertLess(min(radii(skinned(gltf, data, roll))), 0.5)
        self.assertGreater(min(radii(skinned(out, out_bin, roll))), 0.88)
        self.assertFalse(report["chains"][0]["axis_aligned"])


class ExistingTwistBones(unittest.TestCase):
    def with_helper(self, between):
        """LowerArmL gets a bone whose rest pose equals its own, holding half of the weights."""
        gltf, data, b = arm()
        weights = arm_vertices()[1]
        gltf["nodes"].append({"name": "forearm.twist.L"})
        if between:
            gltf["nodes"][1]["children"] = [6]
            gltf["nodes"][6]["children"] = [2]
        else:
            gltf["nodes"][1]["children"] = [2, 6]
        gltf["skins"][0]["joints"].append(6)
        rows = read(gltf, data, 3)
        gltf["skins"][0]["inverseBindMatrices"] = b.add([*rows, rows[LOWER]], FLOAT, "MAT4")
        for v, influence in enumerate(weights):
            if v >= SEGMENTS * 3 and LOWER in influence:
                influence[5] = influence.pop(LOWER)
        joints, values = rows_of(weights, 4, FLOAT)
        attrs = gltf["meshes"][0]["primitives"][0]["attributes"]
        attrs["JOINTS_0"] = b.add(joints, UBYTE, "VEC4")
        attrs["WEIGHTS_0"] = b.add(values, FLOAT, "VEC4")
        gltf, data, _ = finish(gltf, b)
        return gltf, data

    def test_bone_that_nothing_drives_hands_over_its_weights(self):
        for between in (True, False):
            with self.subTest(between=between):
                gltf, data = self.with_helper(between)
                out, _, report = Weights.check(self, gltf, data)
                self.assertEqual(report["chains"][0]["existing_twist_bones"], ["forearm.twist.L"])
                self.assertEqual(report["added_bones"][0]["parent_node_index"], 6 if between else 1)
                self.assertEqual(out["nodes"][6]["name"], "forearm.twist.L")

    def test_bone_that_already_follows_the_hand_is_kept(self):
        gltf, data = self.with_helper(False)
        gltf["nodes"][6]["extensions"] = {"VRMC_node_constraint": {
            "specVersion": "1.0", "constraint": {"roll": {"source": 2, "rollAxis": "X", "weight": 0.5}}}}
        out, out_bin, report = ct.generate_twist_bones_with_bin(gltf, data)
        self.assertEqual((out, out_bin), (gltf, data))
        self.assertEqual(report["not_applied"]["reason"], "already_has_twist_bones")
        self.assertIn("forearm.twist.L", report["not_applied"]["detail"])

    def test_running_twice_adds_nothing_more(self):
        first, first_bin, _ = ct.generate_twist_bones_with_bin(*arm()[:2])
        second, second_bin, report = ct.generate_twist_bones_with_bin(first, first_bin)
        self.assertEqual((second, second_bin), (first, first_bin))
        self.assertEqual(report["not_applied"]["reason"], "already_has_twist_bones")

    def test_spring_bone_keeps_its_weights(self):
        gltf, data = self.with_helper(False)
        gltf["extensions"]["VRMC_springBone"] = {"specVersion": "1.0", "springs": [{"joints": [{"node": 6}]}]}
        out, out_bin, report = ct.generate_twist_bones_with_bin(gltf, data)
        self.assertEqual(report["chains"][0]["existing_twist_bones"], [])
        attrs = out["meshes"][0]["primitives"][0]["attributes"]
        used = {j for js, ws in zip(read(out, out_bin, attrs["JOINTS_0"]), read(out, out_bin, attrs["WEIGHTS_0"]))
                for j, w in zip(js, ws) if w}
        self.assertIn(5, used)


class LeftAlone(unittest.TestCase):
    def check(self, gltf, data, reason):
        out, out_bin, report = ct.generate_twist_bones_with_bin(gltf, data)
        self.assertEqual(out, gltf)
        self.assertEqual(out_bin, data)
        self.assertEqual(report["not_applied"]["reason"], reason)
        self.assertEqual(report["summary"]["bones_added"], 0)
        self.assertTrue(report["not_applied"]["detail"])

    def test_json_without_the_binary_part(self):
        gltf, _, _ = arm()
        self.check(gltf, None, "binary_data_unavailable")

    def test_draco(self):
        gltf, data, _ = arm()
        gltf["meshes"][0]["primitives"][0]["extensions"] = {"KHR_draco_mesh_compression": {"bufferView": 0}}
        self.check(gltf, data, "unsupported_extension")

    def test_meshopt(self):
        gltf, data, _ = arm()
        gltf["bufferViews"][1]["extensions"] = {"EXT_meshopt_compression": {"buffer": 0}}
        self.check(gltf, data, "unsupported_extension")

    def test_mesh_used_with_two_skins(self):
        gltf, data, _ = arm()
        gltf["skins"].append({"joints": [4, 4, 4, 4, 4], "inverseBindMatrices": 3})
        gltf["nodes"].append({"mesh": 0, "skin": 1})
        self.check(gltf, data, "mesh_shared_by_skins")

    def test_no_vertex_on_the_forearm(self):
        gltf, data, _ = arm(weights=[{UPPER: 1.0} for _ in arm_vertices()[0]])
        self.check(gltf, data, "no_vertices_to_redistribute")

    def test_joint_outside_the_skin(self):
        gltf, data, _ = arm(weights=[{40: 1.0} for _ in arm_vertices()[0]])
        self.check(gltf, data, "invalid_accessor")

    def test_unreadable_part_beside_a_readable_one(self):
        gltf, data, _ = arm()
        prims = gltf["meshes"][0]["primitives"]
        prims.append({**copy.deepcopy(prims[0]), "extensions": {"KHR_draco_mesh_compression": {}}})
        out, _, report = ct.generate_twist_bones_with_bin(gltf, data)
        self.assertEqual(report["summary"]["bones_added"], 2)
        self.assertEqual(report["skipped"][0]["reason"], "unsupported_extension")
        self.assertEqual(report["skipped"][0]["primitives"], [{"mesh_index": 0, "primitive_index": 1}])
        self.assertEqual(out["meshes"][0]["primitives"][1], prims[1])


class Routes(unittest.TestCase):
    def test_pipeline_and_cli_write_the_same_model(self):
        gltf, data, _ = arm()
        want, want_bin, _ = ct.generate_twist_bones_with_bin(gltf, data)
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder, "in.vrm")
            source.write_bytes(glb_io.build_glb(gltf, data))
            presets = Path(folder, "presets.json")
            presets.write_text(json.dumps({"schema_version": 1, "presets": {"twist-only": PRESET}}))
            report = hp.run_pipeline_file(source, Path(folder, "a.vrm"), preset="twist-only", presets_path=presets)
            self.assertEqual(report["status"], "ok")
            self.assertIn("5 -> 7", report["stages"][0]["headline"])
            self.assertEqual(cli.main(["twist", str(source), "-o", str(Path(folder, "b.vrm"))]), 0)
            ct.dry_run_twist_file(source, Path(folder, "c.vrm"), Path(folder, "c.json"))
            for name in ("a.vrm", "b.vrm", "c.vrm"):
                out = glb_io.read_glb_file(Path(folder, name))
                self.assertEqual(dict(out.gltf), want)
                self.assertEqual(out.bin_chunk, want_bin)

    def test_vrm0_is_marked_and_still_looks_right(self):
        gltf, data, _ = arm(vrm="0.x")
        _, _, report = Weights.check(self, gltf, data)
        self.assertIn("vrm0_note", report)
        self.assertNotIn("vrm0_note", ct.generate_twist_bones_with_bin(*arm()[:2])[2])


if __name__ == "__main__":
    unittest.main()
