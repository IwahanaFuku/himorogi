"""PMX rigid bodies and joints as spring bones. Synthetic data only.

Run: python -m unittest discover -s Tests/py-core
"""

import math
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "web-viewer" / "py-core"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import convert_pmx as cp  # noqa: E402
import pmx_fixture as fx  # noqa: E402
import vrm_output_verify  # noqa: E402
from pmx_springs import _distance_to_segment, load_physics_rules  # noqa: E402

U = cp.SCALE
GRAVITY = 98 * U / 60
RULES = load_physics_rules()


class SpringTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.model = fx.humanoid()
        self.model.rigid_bodies, self.model.joints = [], []
        self.head = self.model.body("頭", "頭", (0, 18, 0), shape=0, size=(0.8, 0, 0))

    def convert(self):
        self.gltf, data, report = cp.convert_pmx(fx.save(self.model, self.dir / "m"))
        self.nodes = self.gltf["nodes"]
        self.log = report["springs"]
        self.ext = self.gltf["extensions"].get("VRMC_springBone")
        self.assertTrue(vrm_output_verify.verify_gltf(self.gltf)["summary"]["ok"])
        used = [j["node"] for s in (self.ext or {"springs": []})["springs"] for j in s["joints"]]
        self.assertEqual(len(used), len(set(used)), "a node may belong to one chain only")
        self.parent = {c: i for i, n in enumerate(self.nodes) for c in n.get("children", [])}
        for spring in (self.ext or {"springs": []})["springs"]:
            for a, b in zip(spring["joints"], spring["joints"][1:]):
                self.assertIn(a["node"], self.above(b["node"]))
        return self.ext

    def above(self, node):
        while node in self.parent:
            node = self.parent[node]
            yield node

    def world(self, node):
        total = list(self.nodes[node].get("translation", (0, 0, 0)))
        for up in self.above(node):
            total = [a + b for a, b in zip(total, self.nodes[up].get("translation", (0, 0, 0)))]
        return total

    def chain(self, name):
        return next(s for s in self.ext["springs"] if s["name"] == name)

    def names(self, spring):
        return [self.nodes[j["node"]]["name"] for j in spring["joints"]]

    def strand(self, name, top, steps, parent="頭", bodies=True, **options):
        """Bones going down from top, one body each, joined to the head or the bone above."""
        joint = {k: options.pop(k) for k in ("degrees", "spring", "slide") if k in options}
        faces, held = [], self.head
        for i in range(steps):
            here, below = (top[0], top[1] - i, top[2]), (top[0], top[1] - i - 1, top[2])
            bone = f"{name}{i}"
            self.model.bones.append((bone, parent, here, {}))
            faces += self.model.box(here, below, 0.1, lambda t, b=bone: (0, [b], [1.0]))
            if bodies:
                body = self.model.body(bone, bone, (top[0], top[1] - i - 0.5, top[2]), mode=2, **options)
                self.model.joint(held, body, here, **joint)
                held = body
            parent = bone
        self.model.materials[0]["faces"] = self.model.materials[0]["faces"] + faces
        return held

    def test_a_strand_becomes_one_chain(self):
        self.strand("髪", (0, 17.5, 1.5), 3, group=1, damping=0.99, degrees=((-30, 30),) * 3)
        self.convert()
        spring = self.chain("髪0")
        self.assertEqual(self.names(spring), ["髪0", "髪1", "髪2", "髪2_end"])
        # Capsule of length 0.5 and radius 0.1 around the middle: its end is 0.85 below the bone.
        end, last = self.world(spring["joints"][3]["node"]), self.world(spring["joints"][2]["node"])
        for got, want in zip([a - b for a, b in zip(end, last)], (0, -0.85 * U, 0)):
            self.assertAlmostEqual(got, want, places=5)
        self.assertEqual(set(spring["joints"][3]), {"node"})
        joint = spring["joints"][0]
        self.assertAlmostEqual(joint["gravityPower"], GRAVITY, places=3)
        self.assertAlmostEqual(joint["stiffness"], 2 * GRAVITY / math.tan(math.radians(30)), places=3)
        self.assertAlmostEqual(joint["dragForce"], 1 - 0.01 ** (1 / 60) + 0.2, places=3)
        self.assertAlmostEqual(joint["hitRadius"], 0.1 * U, places=5)
        self.assertEqual(len(self.log["table"]), 3)

    def test_limits_and_springs_make_it_stiffer(self):
        for name, degrees, spring in (("甲", 40, 0), ("乙", 10, 0), ("丙", 40, 500)):
            self.strand(name, (0, 17.5, 1.5), 1, degrees=((-degrees, degrees),) * 3, spring=(spring,) * 3)
        self.convert()
        free, tight, sprung = (self.chain(n + "0")["joints"][0]["stiffness"] for n in "甲乙丙")
        self.assertGreater(tight, free * 3)
        # 500 / (mass 1 x length 0.85) in MMD units per second squared.
        self.assertAlmostEqual(sprung - free, 500 / 0.85 * U / 60, places=3)

    def test_limits_of_reversed_joints_count_too(self):
        body = self.strand("髪", (0, 17.5, 1.5), 1, degrees=((-60, 60),) * 3)
        self.model.joint(body, self.head, (0, 17.5, 1.5), degrees=((-5, 20),) * 3)
        self.convert()
        self.assertEqual(self.log["table"][0]["half_range_degrees"], 12.5)

    def test_a_fork_starts_a_second_chain(self):
        trunk = self.strand("幹", (0, 17.5, 1.5), 2)
        first = [b[0] for b in self.model.rigid_bodies].index("幹0")
        self.model.bones.append(("枝", "幹0", (0.5, 16.5, 1.5), {}))
        faces = self.model.box((0.5, 16.5, 1.5), (0.5, 15.5, 1.5), 0.1, lambda t: (0, ["枝"], [1.0]))
        self.model.materials[0]["faces"] = self.model.materials[0]["faces"] + faces
        branch = self.model.body("枝", "枝", (0.5, 16, 1.5), mode=1)
        self.model.joint(first, branch, (0.5, 16.5, 1.5))
        self.convert()
        self.assertEqual(self.names(self.chain("幹0")), ["幹0", "幹1", "幹1_end"])
        self.assertEqual(self.names(self.chain("枝")), ["枝", "枝_end"])
        self.assertEqual(self.log["branches"], ["枝"])
        self.assertGreater(trunk, first)

    def test_skirt_plates_joined_sideways_share_values(self):
        plates = [
            self.strand(name, (x, 12, -1.5), 1, parent="下半身", shape=1, size=(0.3, 0.5, 0.05), damping=d,
                        degrees=((-a, a),) * 3)
            for name, x, a, d in (("前", 0, 10, 0.5), ("横", 1, 50, 0.99))
        ]
        self.convert()
        apart = [self.chain(n)["joints"][0]["stiffness"] for n in ("前0", "横0")]
        self.assertNotAlmostEqual(*apart)
        self.model.joint(*plates, (0.5, 11.5, -1.5))
        self.convert()
        a, b = (self.chain(n)["joints"][0] for n in ("前0", "横0"))
        self.assertAlmostEqual(a["stiffness"], RULES["sheet_stiffness"] * sum(apart) / 2, places=2)
        self.assertEqual((a["stiffness"], a["dragForce"]), (b["stiffness"], b["dragForce"]))
        self.assertEqual(self.log["sheets"], [[["前0", "横0"]]])

    def test_a_ring_joined_in_one_row_is_one_sheet(self):
        """Eight columns of three rows: rows match, and rows without joints belong to it too."""
        firsts = []
        for c in range(8):
            angle = 2 * math.pi * c / 8
            at = (math.sin(angle), 12, -math.cos(angle))
            firsts.append(len(self.model.rigid_bodies))
            self.strand(f"裾{c}_", at, 3, parent="下半身", degrees=((-5 - 5 * c, 5 + 5 * c),) * 3)
        self.convert()
        plain = [[j["stiffness"] for j in self.chain(f"裾{c}_0")["joints"][:-1]] for c in range(8)]
        for a, b in zip(firsts, firsts[1:] + firsts[:1]):
            self.model.joint(a, b, (0, 12, 0))
        self.convert()
        self.assertEqual([len(row) for row in self.log["sheets"][0]], [8, 8, 8])
        self.assertEqual(self.log["harder_towards_tip"], [])
        for row in range(3):
            got = {self.chain(f"裾{c}_0")["joints"][row]["stiffness"] for c in range(8)}
            self.assertEqual(len(got), 1)
            self.assertAlmostEqual(got.pop(), RULES["sheet_stiffness"] * sum(p[row] for p in plain) / 8, places=2)

    def skirt(self, columns=8, rows=3, flat=False, joined=True, radius=2.2):
        """Thighs as capsules and a ring of straight chains around them."""
        model = self.model = fx.humanoid()
        model.rigid_bodies, model.joints = [], []
        for side in "左右":
            hip, knee = model.position(side + "足"), model.position(side + "ひざ")
            middle = [(a + b) / 2 for a, b in zip(hip, knee)]
            model.body(side + "足", side + "足", middle, size=(0.6, math.dist(hip, knee) - 0.6, 0))
        waist = model.body("腰", "下半身", (0, 11.7, 0), shape=0, size=(0.5, 0, 0))
        faces, rings = [], [[] for _ in range(rows)]
        for c in range(columns):
            angle = 2 * math.pi * c / columns
            x, z = radius * math.sin(angle), -radius * math.cos(angle)
            parent, held = "下半身", waist
            for r in range(rows):
                bone, y = f"裾{c}_{r}", 11.5 - 1.5 * r
                model.bones.append((bone, parent, (x, y, z), {}))
                faces += model.box((x, y, z), (x, y - 1.5, z), 0.1, lambda t, b=bone: (0, [b], [1.0]))
                body = model.body(bone, bone, (x, y - 0.75, z), size=(0.1, 1.3, 0), mode=1, group=1, mask=0xFFFD)
                model.joint(held, body, (x, y, z))
                rings[r].append(body)
                parent, held = "下半身" if flat else bone, body
        for ring in rings if joined else []:
            for a, b in zip(ring, ring[1:] + ring[:1]):
                model.joint(a, b, (0, 10, 0))
        model.materials[0]["faces"] = model.materials[0]["faces"] + faces

    def test_a_skirt_with_all_bones_on_one_parent(self):
        """Order known from the joints only: the result is that of a skirt with a hierarchy."""
        self.skirt()
        self.convert()
        wanted = self.gltf
        self.assertEqual(self.log["parents_from_joints"], {})
        self.skirt(flat=True)
        self.convert()
        self.assertEqual(self.gltf, wanted)
        self.assertEqual(len(self.log["parents_from_joints"]), 16)
        self.assertEqual(self.log["parents_from_joints"]["裾3_2"], "裾3_1")

    def test_neighbours_joined_sideways_stay_neighbours(self):
        self.skirt(rows=1)
        self.convert()
        self.assertEqual(self.log["parents_from_joints"], {})
        self.assertEqual(len(self.ext["springs"]), 8)

    def capsules(self, spring):
        """(start, end, radius) in the world of every capsule that the chain can touch."""
        found = []
        for group in spring.get("colliderGroups", []):
            for c in self.ext["colliderGroups"][group]["colliders"]:
                collider = self.ext["colliders"][c]
                shape, origin = collider["shape"].get("capsule"), self.world(collider["node"])
                if shape:
                    found.append((*([a + b for a, b in zip(origin, shape[k])] for k in ("offset", "tail")),
                                  shape["radius"]))
        return found

    def test_legs_get_wider_colliders_towards_a_skirt(self):
        self.skirt()
        self.convert()
        plain, wide = 0.6 * U, 0.6 * U * RULES["leg_cover"]["wider"]
        radii = {c: {round(r, 5) for *_, r in self.capsules(self.chain(f"裾{c}_0"))} for c in range(8)}
        self.assertEqual(radii[0], {round(wide, 5)})  # in front
        self.assertEqual(radii[2], {round(wide, 5)})  # at the side
        self.assertEqual(radii[4], {round(plain, 5)})  # behind
        # In front some lie across the thigh, from the middle outwards. None reaches further
        # forward than the thigh.
        front = self.capsules(self.chain("裾0_0"))
        self.assertTrue(any(abs(a[1] - b[1]) < 1e-6 and abs(abs(a[0] - b[0]) - 1.8 * U) < 1e-5 for a, b, _ in front))
        for a, b, r in front:
            self.assertLessEqual(max(a[2], b[2]) + r, plain + 0.1 * U + 1e-5)
        # Nothing is pushed in the pose of the file, and every radius is still allowed.
        for spring in self.ext["springs"]:
            for before, joint in zip(spring["joints"], spring["joints"][1:]):
                tip = self.world(joint["node"])
                for a, b, r in self.capsules(spring):
                    self.assertGreaterEqual(_distance_to_segment(tip, a, b) - r - before["hitRadius"], -1e-5)

    def test_only_sheets_get_leg_covers(self):
        self.skirt(joined=False)
        self.convert()
        self.assertEqual(self.log["leg_covers"], [])
        self.assertEqual({round(r, 5) for s in self.ext["springs"] for *_, r in self.capsules(s)}, {round(0.6 * U, 5)})

    def test_only_a_long_chain_gets_harder_towards_its_tip(self):
        for name, x, steps in (("短", 0, 3), ("長", 1, 7)):
            self.strand(name, (x, 17.5, 1.5), steps, degrees=((-30, 30),) * 3)
        self.convert()
        self.assertEqual(self.log["harder_towards_tip"], ["長0"])
        short, long = ([j["stiffness"] for j in self.chain(n)["joints"][:-1]] for n in ("短0", "長0"))
        for got in short:
            self.assertAlmostEqual(got, short[0], places=3)
        for got, times in zip(long, (1, 1, 5, 9, 13, 17, 17)):
            self.assertAlmostEqual(got / short[0], times, places=2)

    def test_weights_welded_to_a_plate_get_no_spring(self):
        cloth = self.strand("布", (0, 12, -1.5), 1, parent="下半身")
        self.model.bones += [("錘", "布0", (0, 11.5, -1.5), {}), ("飾り", "布0", (0, 11.2, -1.5), {})]
        faces = self.model.box((0, 11.2, -1.5), (0, 11, -1.5), 0.1, lambda t: (0, ["飾り"], [1.0]))
        self.model.materials[0]["faces"] = self.model.materials[0]["faces"] + faces
        for name in ("錘", "飾り"):
            body = self.model.body(name, name, (0, 11, -1), mode=1)
            self.model.joint(cloth, body, (0, 11.5, -1.5), degrees=((0, 0),) * 3)
        self.convert()
        self.assertEqual(self.names(self.chain("布0")), ["布0", "布0_end"])
        self.assertEqual((self.log["without_weights"], self.log["welded"]), (["錘"], ["飾り"]))

    def test_colliders_keep_place_shape_and_groups(self):
        # A forearm capsule along the arm: it must follow the arm into the T-pose.
        elbow, wrist = self.model.position("左ひじ"), self.model.position("左手首")
        middle = [(a + b) / 2 for a, b in zip(elbow, wrist)]
        self.model.body("腕", "左ひじ", middle, size=(0.4, 2, 0), group=2, rotation=(0, 0, math.pi / 2 - fx.ARM_SLOPE))
        self.model.body("敵", "上半身", (0, 14, 0), shape=0, size=(0.5, 0, 0), group=3)
        self.strand("髪", (0, 17.5, 1.5), 1, mask=0xFFFF & ~(1 << 3))
        self.convert()
        shapes = {self.nodes[c["node"]]["name"]: c for c in self.ext["colliders"]}
        self.assertEqual(set(shapes), {"頭", "左ひじ"})  # group 3 is masked out
        self.assertAlmostEqual(shapes["頭"]["shape"]["sphere"]["radius"], 0.8 * U)
        capsule = shapes["左ひじ"]["shape"]["capsule"]
        origin = self.world(shapes["左ひじ"]["node"])
        ends = sorted([[a + b for a, b in zip(origin, capsule[k])] for k in ("offset", "tail")])
        self.assertAlmostEqual(ends[1][0] - ends[0][0], 2 * U, places=5)
        for end in ends:
            self.assertAlmostEqual(end[1], origin[1], places=5)
            self.assertAlmostEqual(end[2], 0, places=5)

    def test_box_colliders_become_capsules(self):
        self.model.body("胸", "上半身2", (0, 15, 0), shape=1, size=(1.0, 0.8, 0.2))
        self.strand("髪", (0, 17.5, 1.5), 1)
        self.convert()
        capsules = [c["shape"]["capsule"] for c in self.ext["colliders"] if "capsule" in c["shape"]]
        self.assertEqual(len(capsules), 4)
        for c in capsules:
            self.assertAlmostEqual(c["radius"], 0.2 * U)
            self.assertAlmostEqual(abs(c["offset"][0]) + c["radius"], 1.0 * U, places=5)
        heights = sorted(c["offset"][1] - 1.0 * U for c in capsules)
        self.assertAlmostEqual(heights[-1] - heights[0] + 0.4 * U, 1.6 * U, places=5)

    def test_contact_at_rest_does_not_push_the_hair(self):
        # The tip starts 0.05 outside the head: the hit radius shrinks to that gap.
        self.strand("髪", (0, 18.85, 0.85), 1)
        self.convert()
        joint = self.chain("髪0")["joints"][0]
        self.assertAlmostEqual(joint["hitRadius"], 0.05 * U, places=5)
        self.strand("奥", (0, 18.9, 0.1), 1)  # ends deep inside the head
        self.convert()
        self.assertEqual(self.log["touching_at_rest"], {"頭": {"ignored_by": ["奥0"]}})
        self.assertNotIn("colliderGroups", self.chain("奥0"))
        self.assertIn("colliderGroups", self.chain("髪0"))

    def test_what_cannot_be_ported_is_recorded(self):
        self.strand("髪", (0, 17.5, 1.5), 1)
        self.model.bones[-1] = ("髪0", "頭", (0, 17.5, 1.5), {"grant": ("首", 0.5)})
        sliding = self.model.body("首", "首", self.model.position("首"), mode=1)
        self.model.joint(self.head, sliding, (0, 16.4, 0), slide=0.5)
        self.convert()
        self.assertEqual(self.log["on_humanoid_bone"], ["首"])
        self.assertEqual(self.log["constraint_replaced"], ["髪0"])

    def test_a_model_without_moving_bodies_gets_no_extension(self):
        self.assertIsNone(self.convert())
        self.assertNotIn("VRMC_springBone", self.gltf["extensionsUsed"])


class NegativeGrantTest(unittest.TestCase):
    def test_a_partial_turn_is_kept(self):
        """A bone that takes back 40 % of its parent: helper, far target and aim."""
        model = fx.humanoid()
        model.bones += [("布", "左肩", (1.4, 15.6, 0), {"grant": ("左肩", 0.5)}),
                        ("裾", "布", (1.9, 15.4, 0), {"grant": ("布", -0.4)})]
        faces = model.box((1.9, 15.4, 0), (2.5, 15, 0), 0.2, lambda t: (0, ["裾"], [1.0]))
        model.materials[0]["faces"] = model.materials[0]["faces"] + faces
        with tempfile.TemporaryDirectory() as folder:
            gltf, _, report = cp.convert_pmx(fx.save(model, folder))
        nodes = gltf["nodes"]
        by_name = {n["name"]: i for i, n in enumerate(nodes)}
        parent = {c: i for i, n in enumerate(nodes) for c in n.get("children", [])}
        get = lambda n: nodes[by_name[n]]["extensions"]["VRMC_node_constraint"]["constraint"]  # noqa: E731
        self.assertEqual(report["skeleton"]["grants"]["constraint"]["裾"], ["counter", "布", -0.4])
        self.assertEqual(get("裾_part")["rotation"], {"source": by_name["布"], "weight": 0.6})
        self.assertEqual(get("裾")["aim"], {"source": by_name["裾_aim"], "weight": 1.0, "aimAxis": "PositiveX"})
        self.assertEqual(parent[by_name["裾_part"]], parent[by_name["布"]])
        self.assertEqual(nodes[by_name["裾_part"]]["translation"], nodes[by_name["布"]]["translation"])
        # Turn the parent by 30 degrees about Z: the bone must point 18 degrees up.
        turn = lambda v, a: (v[0] * math.cos(a) - v[1] * math.sin(a), v[0] * math.sin(a) + v[1] * math.cos(a))  # noqa: E731
        target = turn(nodes[by_name["裾_aim"]]["translation"], math.radians(18))
        bone = turn(nodes[by_name["裾"]]["translation"], math.radians(30))
        angle = math.degrees(math.atan2(target[1] - bone[1], target[0] - bone[0]))
        self.assertAlmostEqual(angle, 18, delta=0.1)


if __name__ == "__main__":
    unittest.main()
