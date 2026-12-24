"""PMX rigid bodies and joints as VRM spring bones (VRMC_springBone 1.0).

MMD moves bodies with a physics engine and lets bones follow; a VRM spring bone
only swings a chain of bones towards its rest shape. So this is a translation of
intent, not of the simulation. The numbers and the rules behind them are in
``rules/pmx_physics.json``.

- Bodies that follow a bone (mode 0) become colliders on that bone.
- Bones moved by a body (mode 1 and 2) swing. A joint is placed at every such
  bone; the chain ends at the far end of the last body.
- Mode 2 (physics with the position taken from the bone) is what a spring bone
  does. Mode 1 can also carry the bone away; that part is lost.
- A fork continues along its longest branch; every other branch starts a chain
  of its own, because a node may belong to one chain only.
- Some skirts hang every bone from one parent and keep the order from top to hem in
  the joints alone. That order becomes the hierarchy first; the pose and the weights stay.
- The legs get wider colliders towards a skirt, because only the tips of its chains
  collide and a raised thigh would pass between them. See ``_leg_covers``.
- Sideways links (skirts, cloaks) have no counterpart. The bones they connect get
  the same averaged values, so that neighbours swing alike.
- A body that its joints cannot turn (a weight welded to a cloth plate) moves
  rigidly with its parent and gets no spring.
- Spring bones have no angle limits. Tight limits become a higher stiffness.
- Only the tip of a section collides in VRM. Swinging bodies do not collide with
  each other.

Reference (read, not copied): VRMC_springBone 1.0,
https://github.com/vrm-c/vrm-specification
"""

from __future__ import annotations

import json
import math
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pmx_reader as px

RULES_PATH = Path(__file__).resolve().parent / "rules" / "pmx_physics.json"
SPHERE, BOX, CAPSULE = 0, 1, 2
SAME_PLACE = 0.001  # metres
PLAIN, LAP = -1, -2  # kinds of collider; a number from 0 is a cover for that chain alone
FREE = (-math.pi, math.pi)

Vec = tuple[float, float, float]


def load_physics_rules(path: Path | str | None = None) -> dict[str, Any]:
    return json.loads(Path(path or RULES_PATH).read_text(encoding="utf-8"))


def _add(a: Vec, b: Vec, k: float = 1.0) -> Vec:
    return (a[0] + b[0] * k, a[1] + b[1] * k, a[2] + b[2] * k)


def _dot(a: Vec, b: Vec) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def euler_axes(rotation: Vec) -> tuple[Vec, Vec, Vec]:
    """Body axes in PMX space. MMD applies Z, then X, then Y."""
    (cx, cy, cz), (sx, sy, sz) = map(math.cos, rotation), map(math.sin, rotation)
    return (
        (cy * cz + sy * sx * sz, cx * sz, -sy * cz + cy * sx * sz),
        (-cy * sz + sy * sx * cz, cx * cz, sy * sz + cy * sx * cz),
        (sy * cx, -sx, cy * cx),
    )


def _distance_to_segment(p: Vec, a: Vec, b: Vec) -> float:
    ab = _add(b, a, -1.0)
    square = _dot(ab, ab)
    t = max(0.0, min(1.0, _dot(_add(p, a, -1.0), ab) / square)) if square > 0 else 0.0
    return math.dist(p, _add(a, ab, t))


class Springs:
    """Chooses the chains first, then writes the extension once the nodes exist."""

    def __init__(self, model: px.PmxModel, skeleton: Any, weighted: set[int], scale: float,
                 matrix: Callable, turn: Callable) -> None:
        self.model, self.skeleton, self.scale = model, skeleton, scale
        self.rules = load_physics_rules()
        self._matrix, self._turn = matrix, turn
        self.left: Counter[str] = Counter()
        self.log: dict[str, Any] = {
            "chains": 0, "joints": 0, "colliders": 0, "parents_from_joints": {},
            "leg_covers": [], "branches": [], "sheets": [], "harder_towards_tip": [],
            "welded": [], "without_weights": [], "on_humanoid_bone": [], "on_merged_bone": [],
            "constraint_replaced": [], "position_not_ported": [], "touching_at_rest": {}, "table": [],
        }
        bones, bodies = model.bones, model.rigid_bodies
        self._hang_from_joints()
        carrying = {skeleton.weight_target(b) for b in weighted}
        for bone in list(carrying):
            carrying.update(skeleton.ancestors(bone))

        self.body_of: dict[int, int] = {}
        for index, body in enumerate(bodies):
            bone = body.bone
            if body.mode == 0 or bone < 0:
                continue
            name = bones[bone].name
            if bone in skeleton.vrm_name:
                self.log["on_humanoid_bone"].append(name)
            elif bone in skeleton.merged or bone in skeleton.above_hips:
                self.log["on_merged_bone"].append(name)
            elif bone not in carrying:
                self.log["without_weights"].append(name)
            elif bone in self.body_of:
                self.left["second_body_on_a_bone"] += 1
            else:
                self.body_of[bone] = index
        self._read_joints()
        for bone in [b for b in self.body_of if self._is_welded(b)]:
            self.log["welded"].append(bones[bone].name)
            del self.body_of[bone]
        for bone in self.body_of:
            if bodies[self.body_of[bone]].mode == 1 and self.loose[bone]:
                self.log["position_not_ported"].append(bones[bone].name)
            if skeleton.constraints.pop(bone, None):
                self.log["constraint_replaced"].append(bones[bone].name)
        self.chains = self._find_chains()
        self._finish_chains()

    # -- reading ----------------------------------------------------------

    def _hang_from_joints(self) -> None:
        """Give swinging bones that share one parent the order that their joints describe.

        Of two joined neighbours, B hangs from A when B starts beyond the middle of the
        body of A, in the direction in which that body hangs from its bone. Plates that
        are joined side by side start next to each other, so they stay neighbours.
        """
        model, skeleton, k = self.model, self.skeleton, self.scale
        parent, rest = skeleton.parent, skeleton.rest
        body_of: dict[int, int] = {}
        for index, body in enumerate(model.rigid_bodies):
            bone = body.bone
            if body.mode == 0 or bone < 0 or bone in body_of or parent[bone] < 0:
                continue
            if bone in skeleton.vrm_name or bone in skeleton.merged or bone in skeleton.above_hips:
                continue
            body_of[bone] = index
        links: dict[int, set[int]] = {}
        for joint in model.joints:
            if joint.body_a < 0 or joint.body_b < 0:
                continue
            a, b = (model.rigid_bodies[i].bone for i in (joint.body_a, joint.body_b))
            if a != b and body_of.get(a) == joint.body_a and body_of.get(b) == joint.body_b and (
                parent[a] == parent[b] and skeleton.world_rotation[a] == skeleton.world_rotation[b]
            ):
                links.setdefault(a, set()).add(b)
                links.setdefault(b, set()).add(a)

        hang: dict[int, Vec] = {}
        for bone in links:
            x, y, z = model.rigid_bodies[body_of[bone]].position
            hang[bone] = _add((x * k, y * k, -z * k), rest[bone], -1.0)
        steepest = math.cos(math.radians(self.rules["hanging_degrees"]))
        above = {}
        for bone in links:
            best = steepest
            for up in sorted(links[bone]):
                step, reach = _add(rest[bone], rest[up], -1.0), math.hypot(*hang[up])
                if min(reach, math.hypot(*step)) <= SAME_PLACE:
                    continue
                forward = _dot(step, hang[up]) / reach
                if forward > reach and forward / math.hypot(*step) > best:
                    above[bone], best = up, forward / math.hypot(*step)
        for bone, up in above.items():
            if bone not in skeleton.ancestors(up):  # never close a loop
                parent[bone] = up
                self.log["parents_from_joints"][model.bones[bone].name] = model.bones[up].name

    def _read_joints(self) -> None:
        """Limits and springs that hold each bone to a bone above it; sideways links."""
        bodies, skeleton = self.model.rigid_bodies, self.skeleton
        above = {bone: set(skeleton.ancestors(bone)) for bone in self.body_of}
        self.limits: dict[int, list[tuple[float, float]]] = {}
        self.frames: dict[int, tuple[Vec, Vec, Vec]] = {}
        self.spring: dict[int, list[float]] = {}
        self.loose: Counter[int] = Counter()
        self.sideways: list[tuple[int, int]] = []
        for joint in self.model.joints:
            a, b = joint.body_a, joint.body_b
            if a < 0 or b < 0:
                self.left["joints_without_body"] += 1
                continue
            bone_a, bone_b = (skeleton.resolve(bodies[i].bone) if bodies[i].bone >= 0 else -1 for i in (a, b))
            moving_a, moving_b = self.body_of.get(bone_a) == a, self.body_of.get(bone_b) == b
            flipped = moving_a and bone_b in above[bone_a]
            if not flipped and not (moving_b and bone_a in above[bone_b]):
                if moving_a and moving_b and bone_a != bone_b:
                    self.sideways.append((bone_a, bone_b))
                elif moving_a != moving_b:
                    # Held by a body beside the chain: use it when nothing better is known.
                    self._hold(bone_a if moving_a else bone_b, joint.values, moving_a, weak=True)
                else:
                    self.left["other_joints"] += 1
                continue
            self._hold(bone_a if flipped else bone_b, joint.values, flipped)

    def _hold(self, bone: int, v: tuple[float, ...], flipped: bool, weak: bool = False) -> None:
        if weak and bone in self.limits:
            return
        ranges = []
        for low, high in zip(v[12:15], v[15:18]):
            if low > high:  # the engine reads this as "no limit"
                low, high = FREE
            ranges.append((-high, -low) if flipped else (low, high))
        if any(v[6:12]):
            self.loose[bone] += 1
        if bone not in self.limits:
            self.limits[bone], self.spring[bone] = ranges, list(v[21:24])
            self.frames[bone] = euler_axes(v[3:6])
            return
        self.limits[bone] = [
            (max(a, c), min(b, d)) if max(a, c) <= min(b, d) else (a, b)
            for (a, b), (c, d) in zip(self.limits[bone], ranges)
        ]
        self.spring[bone] = [a + b for a, b in zip(self.spring[bone], v[21:24])]

    def _is_welded(self, bone: int) -> bool:
        tight = math.radians(self.rules["welded_degrees"])
        return bone in self.limits and all(b - a <= tight for a, b in self.limits[bone])

    # -- chains -----------------------------------------------------------

    def _find_chains(self) -> list[list[int]]:
        skeleton, place = self.skeleton, self.skeleton.position
        children: dict[int, list[int]] = {}
        starts = []
        for bone in self.body_of:
            up = next((b for b in skeleton.ancestors(bone) if b in self.body_of), -1)
            children.setdefault(up, []).append(bone)
        depth: dict[int, int] = {}
        for bone in sorted(self.body_of, key=lambda b: -len(skeleton.ancestors(b))):
            depth[bone] = 1 + max((depth[c] for c in children.get(bone, ())), default=0)
        chains = []
        starts = sorted(children.get(-1, ()), reverse=True)
        while starts:
            chain = [starts.pop()]
            while True:
                here = chain[-1]
                below = children.get(here, [])
                usable = [c for c in below if math.dist(place[c], place[here]) > SAME_PLACE]
                follow = max(usable, key=lambda c: (depth[c], -c), default=None)
                rest = [c for c in below if c != follow]
                starts += sorted(rest, reverse=True)
                self.log["branches"] += [self.model.bones[c].name for c in rest]
                if follow is None:
                    break
                chain.append(follow)
            chains.append(chain)
        return chains

    def _tail(self, bone: int) -> Vec:
        """Offset from the last bone of a chain to its tip, in the T-pose.

        It points at the centre of the body, where gravity pulls in MMD. The tail
        that the editor shows often points elsewhere and would make hair sag.
        """
        info, body = self.model.bones[bone], self.model.rigid_bodies[self.body_of[bone]]
        rest, k = self.skeleton.rest, self.scale
        x, y, z = body.position
        offset = _add((x * k, y * k, -z * k), rest[bone], -1.0)
        length = math.hypot(*offset)
        if body.shape == CAPSULE:
            size = body.size[0] + body.size[1] / 2
        else:
            size = body.size[0] if body.shape == SPHERE else max(body.size)
        reach = length + size * k
        if length < 0.1 * reach:  # the body sits on the joint: fall back to the tail
            if info.tail_bone is not None and info.tail_bone >= 0:
                offset = _add(rest[info.tail_bone], rest[bone], -1.0)
            else:
                x, y, z = info.tail_offset or (0.0, 0.0, 0.0)
                offset = (x * k, y * k, -z * k)
            length = math.hypot(*offset)
        if length > SAME_PLACE:
            offset = tuple(c * max(reach, 2 * SAME_PLACE) / length for c in offset)
        else:
            offset = (0.0, -max(reach, 2 * SAME_PLACE), 0.0)
        return self._turn(self._matrix(self.skeleton.world_rotation[bone]), offset)

    # -- values -----------------------------------------------------------

    def _values(self, bone: int, tail: Vec) -> dict[str, float]:
        rules, body = self.rules, self.model.rigid_bodies[self.body_of[bone]]
        rate = rules["frame_rate"]
        gravity = rules["mmd_gravity"] * self.scale / rate
        keep = 1.0 - min(1.0, max(0.0, (body.linear_damping + body.angular_damping) / 2))
        low, high = rules["drag_range"]
        drag = min(high, max(low, 1.0 - keep ** (1.0 / rate) + rules["joint_loss"]))

        length = math.hypot(*tail)
        # Only turns across the bone move its tip.
        inverse = self._matrix((*(-c for c in self.skeleton.world_rotation[bone][:3]),
                                self.skeleton.world_rotation[bone][3]))
        x, y, z = self._turn(inverse, tail)
        along = (x / length, y / length, -z / length)
        half = spring = 0.0
        if bone in self.limits:
            across = [1.0 - _dot(axis, along) ** 2 for axis in self.frames[bone]]
            total = sum(across)
            half = sum(w * (b - a) / 2 for w, (a, b) in zip(across, self.limits[bone])) / total
            spring = sum(w * s for w, s in zip(across, self.spring[bone])) / total
        else:
            half = math.pi
        low, high = map(math.radians, rules["half_range_degrees"])
        held = rules["limit_hold"] * gravity / math.tan(min(high, max(low, half)))
        units = length / self.scale
        pull = max(0.0, spring) / (max(body.mass, 1e-3) * units) * self.scale / rate
        low, high = rules["stiffness_range"]
        return {
            "stiffness": min(high, max(low, held + pull)),
            "gravityPower": gravity,
            "dragForce": drag,
            "half_range": math.degrees(min(half, math.pi)),
            "from_spring": pull,
        }

    def _finish_chains(self) -> None:
        """Tail and values of every bone; what is joined sideways moves as one sheet.

        VRM cannot tie a bone to its neighbour, and each tip meets the colliders alone.
        A sheet therefore tears whenever its bones swing far, so its rows share one
        stiffness and are held several times harder. A long chain on its own has no limit
        that keeps it from curling up, so it gets harder towards its tip.
        """
        self.tails: dict[int, Vec] = {}
        self.values: dict[int, dict[str, float]] = {}
        chain_of = {}
        for k, chain in enumerate(self.chains):
            for bone, below in zip(chain, chain[1:]):
                self.tails[bone] = _add(self.skeleton.position[below], self.skeleton.position[bone], -1.0)
            self.tails[chain[-1]] = self._tail(chain[-1])
            for bone in chain:
                self.values[bone] = self._values(bone, self.tails[bone])
                chain_of[bone] = k

        group = list(range(len(self.chains)))

        def root(k: int) -> int:
            while group[k] != k:
                k = group[k]
            return k

        for a, b in self.sideways:
            if a in chain_of and b in chain_of:
                group[root(chain_of[a])] = root(chain_of[b])
        members: dict[int, list[list[int]]] = {}
        for k, chain in enumerate(self.chains):
            members.setdefault(root(k), []).append(chain)

        self.in_sheet = {b for chains in members.values() if len(chains) > 1 for c in chains for b in c}
        names = self.model.bones
        lone = self.rules["lone_chain"]
        for chains in members.values():
            if len(chains) > 1:
                rows = [[c[depth] for c in chains if len(c) > depth] for depth in range(max(map(len, chains)))]
                for row in rows:
                    for key in ("stiffness", "dragForce"):
                        mean = sum(self.values[bone][key] for bone in row) / len(row)
                        for bone in row:
                            self.values[bone][key] = mean
                    for bone in row:
                        self.values[bone]["stiffness"] *= self.rules["sheet_stiffness"]
                self.log["sheets"].append([[names[bone].name for bone in row] for row in rows])
            elif len(chains[0]) > lone["longest_free"]:
                for depth, bone in enumerate(chains[0]):
                    harder = 1.0 + lone["added_per_joint"] * max(0, depth - 1)
                    self.values[bone]["stiffness"] *= min(lone["most"], harder)
                self.log["harder_towards_tip"].append(names[chains[0][0]].name)

    # -- colliders --------------------------------------------------------

    def _to_t_pose(self, bone: int, point: Vec) -> Vec:
        turned = self._turn(self._matrix(self.skeleton.world_rotation[bone]), _add(point, self.skeleton.rest[bone], -1.0))
        return _add(self.skeleton.posed[bone], turned)

    def _shapes(self, index: int) -> list[tuple[Vec, Vec | None, float]]:
        """A body as (start, end or None, radius), in metres and in the pose of the file."""
        body, k = self.model.rigid_bodies[index], self.scale

        def place(p: Vec) -> Vec:
            return (p[0] * k, p[1] * k, -p[2] * k)

        axes = euler_axes(body.rotation)
        if body.shape == BOX:
            order = sorted(range(3), key=lambda i: -body.size[i])
            (long, wide, thin), (a, b, c) = (tuple(body.size[i] for i in order), order)
            if min(thin, wide) <= 0:
                return []
            count = min(self.rules["max_capsules_per_box"], max(1, math.ceil(wide / thin - 0.25)))
            radius = thin if count > 1 else math.sqrt(wide * thin)
            out = []
            for i in range(count):
                side = 0.0 if count == 1 else (wide - radius) * (2 * i / (count - 1) - 1)
                middle = _add(body.position, axes[b], side)
                half = max(0.0, long - radius)
                out.append((place(_add(middle, axes[a], -half)), place(_add(middle, axes[a], half)), radius * k))
            return out
        if body.size[0] <= 0:
            return []
        if body.shape == CAPSULE and body.size[1] > 0:
            half = body.size[1] / 2
            return [(place(_add(body.position, axes[1], -half)), place(_add(body.position, axes[1], half)),
                     body.size[0] * k)]
        return [(place(body.position), None, body.size[0] * k)]

    def _leg_covers(
        self, chain: list[int], tips: list[Vec], index: int, number: int, start: Vec, end: Vec | None, size: float,
    ) -> list[tuple[int, list[tuple[float, list[tuple[Vec, Vec, float]]]]]]:
        """Wider capsules that stand in for a thigh towards one chain of a skirt.

        A spring bone collides with its tips only, so a thigh that rises between two
        chains, or between two tips, goes through the cloth. A cover is several times as
        wide as the thigh but set back, so that it touches the surface of the thigh where
        the chain hangs and reaches no further out. Two kinds: LAP, a row of capsules lying
        across the thigh, from the middle of the lap outwards, for chains in front; and one
        along the thigh, facing the chain.
        Chains behind keep the thigh as it is. Every kind comes in the sizes of
        collider_scales, largest first.
        """
        skeleton, rules, bone = self.skeleton, self.rules["leg_cover"], self.model.rigid_bodies[index].bone
        limb = skeleton.human_above(skeleton.weight_target(bone)) if bone >= 0 else -1
        if end is None or chain[0] not in self.in_sheet:
            return []
        if not skeleton.vrm_name.get(limb, "").endswith("UpperLeg"):
            return []
        if skeleton.vrm_name.get(skeleton.human_above(chain[0]), "").endswith(("Leg", "Foot", "Toes")):
            return []  # trousers and boots move with the leg
        hips = [skeleton.rest[skeleton.human[side + "UpperLeg"]] for side in ("left", "right")]
        middle = [(a + b) / 2 for a, b in zip(*hips)]
        x, z = (sum(t[axis] for t in tips) / len(tips) - middle[axis] for axis in (0, 2))
        away = math.hypot(x, z)
        if away <= SAME_PLACE or z / away <= rules["behind"]:
            return []
        out = (x / away, 0.0, z / away) if z >= 0 else (math.copysign(1.0, x), 0.0, 0.0)
        wide, scales, covers = size * rules["wider"], self.rules["collider_scales"], []
        if z > 0:
            half = abs(start[0] + end[0] - 2 * middle[0]) / 2
            last = max(1, math.ceil(math.dist(start, end) / (wide * rules["lap_step"])))
            row = [_add(start, _add(end, start, -1.0), j / last) for j in range(last + 1)]
            covers.append((LAP, [
                (s, [((x - half, y, z + size * s - wide), (x + half, y, z + size * s - wide), wide) for x, y, z in row])
                for s in scales
            ]))
        covers.append((number, [
            (s, [(_add(start, out, size * s - wide), _add(end, out, size * s - wide), wide)]) for s in scales
        ]))
        return covers

    def write(self, gltf: dict[str, Any], node_of: dict[int, int]) -> None:
        """Add the extension and the end nodes to the model."""
        model, skeleton, nodes = self.model, self.skeleton, gltf["nodes"]
        bodies, bones, place = model.rigid_bodies, model.bones, skeleton.position
        solids = []  # (body index, node, node position, start, end, radius)
        for index, body in enumerate(bodies):
            if body.mode != 0:
                continue
            bone = skeleton.weight_target(body.bone) if body.bone >= 0 else -1
            while bone >= 0 and bone not in node_of:
                bone = skeleton.parent[bone]
            shapes = self._shapes(index) if bone >= 0 else []
            if not shapes:
                self.left["colliders_without_bone_or_size"] += 1
            solids += [(index, node_of[bone], place[bone], *shape) for shape in shapes]

        users: dict[tuple[int, float, int, int], list[int]] = {}
        covers: dict[tuple[int, float, int, int], tuple[Vec, Vec, float]] = {}
        springs = []
        for number, chain in enumerate(c for c in self.chains if all(b in node_of for b in c)):
            # Contact is judged in the pose of the file, where the author placed the bodies.
            tips = [skeleton.rest[b] for b in chain[1:]]
            turn_back = self._matrix((*(-c for c in skeleton.world_rotation[chain[-1]][:3]),
                                      skeleton.world_rotation[chain[-1]][3]))
            tips.append(_add(skeleton.rest[chain[-1]], self._turn(turn_back, self.tails[chain[-1]])))
            radius = []
            for bone in chain:
                body = bodies[self.body_of[bone]]
                # A plate touches with its whole face in MMD, but only its tip collides here.
                plate = sorted(body.size)[self.rules["plate_side"]]
                radius.append((plate if body.shape == BOX else body.size[0]) * self.scale)
            for k, (index, _, _, start, end, size) in enumerate(solids):
                near = [
                    i for i, b in enumerate(chain)
                    if bodies[index].collision_mask >> bodies[self.body_of[b]].group & 1
                    and bodies[self.body_of[b]].collision_mask >> bodies[index].group & 1
                ]
                if not near:
                    continue
                found = []
                for kind, shapes in self._leg_covers(chain, tips, index, number, start, end, size):
                    for s, parts in shapes:
                        gaps = {i: min(_distance_to_segment(tips[i], a, b) - r for a, b, r in parts) for i in near}
                        if min(gaps.values()) >= 0:
                            found.append(kind)
                            for i, gap in gaps.items():
                                radius[i] = max(0.0, min(radius[i], gap))
                            for j, part in enumerate(parts):
                                covers[k, s, kind, j] = part
                                users.setdefault((k, s, kind, j), []).append(number)
                            break
                if found:
                    self.log["leg_covers"].append([model.bones[chain[0]].name, bodies[index].name])
                if number in found:
                    continue
                gaps = {i: _distance_to_segment(tips[i], start, end or start) for i in near}
                level = next((s for s in self.rules["collider_scales"] if min(gaps.values()) >= size * s), None)
                if level != 1.0:
                    note = self.log["touching_at_rest"].setdefault(bodies[index].name, {})
                    key = "ignored_by" if level is None else "made_smaller_for"
                    note.setdefault(key, []).append(bones[chain[0]].name)
                if level is None:
                    continue
                for i, gap in gaps.items():
                    radius[i] = max(0.0, min(radius[i], gap - size * level))
                users.setdefault((k, level, PLAIN, 0), []).append(number)
            joints = []
            for bone, hit in zip(chain, radius):
                v = self.values[bone]
                joints.append({
                    "node": node_of[bone], "hitRadius": round(hit, 5), "stiffness": round(v["stiffness"], 4),
                    "gravityPower": round(v["gravityPower"], 4), "gravityDir": [0.0, -1.0, 0.0],
                    "dragForce": round(v["dragForce"], 4),
                })
                self.log["table"].append({
                    "bone": bones[bone].name, "chain": number, "half_range_degrees": round(v["half_range"], 1),
                    "stiffness": round(v["stiffness"], 4), "from_joint_spring": round(v["from_spring"], 4),
                    "drag": round(v["dragForce"], 4), "hit_radius": round(hit, 5),
                })
            last = chain[-1]
            nodes.append({"name": f"{bones[last].name}_end", "translation": list(self.tails[last])})
            nodes[node_of[last]].setdefault("children", []).append(len(nodes) - 1)
            joints.append({"node": len(nodes) - 1})
            springs.append({"name": bones[chain[0]].name, "joints": joints})
            self.log["joints"] += len(chain)
        if not springs:
            return

        # Colliders used by the same chains share a group.
        colliders, groups = [], {}
        for key, chains in sorted(users.items()):
            index, node, origin, start, end, size = solids[key[0]]
            start, end, size = covers.get(key, (start, end, size * key[1]))
            start = self._to_t_pose(bodies[index].bone, start)
            end = None if end is None else self._to_t_pose(bodies[index].bone, end)
            shape: dict[str, Any] = {"offset": list(_add(start, origin, -1.0)), "radius": size}
            if end is not None:
                shape["tail"] = list(_add(end, origin, -1.0))
            groups.setdefault(tuple(chains), []).append(len(colliders))
            colliders.append({"node": node, "shape": {"capsule" if end is not None else "sphere": shape}})
        for g, chains in enumerate(groups):
            for number in chains:
                springs[number].setdefault("colliderGroups", []).append(g)
        body: dict[str, Any] = {"specVersion": "1.0"}
        if colliders:
            body["colliders"] = colliders
            body["colliderGroups"] = [{"name": f"group{g}", "colliders": c} for g, c in enumerate(groups.values())]
        body["springs"] = springs
        gltf["extensions"]["VRMC_springBone"] = body
        gltf["extensionsUsed"].append("VRMC_springBone")
        self.log["chains"], self.log["colliders"] = len(springs), len(colliders)
        used = {solids[k][0] for k, *_ in users}
        self.left["colliders_nothing_can_touch"] = sum(
            1 for i, b in enumerate(bodies) if b.mode == 0 and i not in used)
