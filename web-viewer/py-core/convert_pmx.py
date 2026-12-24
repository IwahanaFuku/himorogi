"""PMX to VRM 1.0 conversion (experimental, standard library only).

``convert_pmx`` reads a PMX file, checks its terms with ``pmx_terms_gate`` and
returns glTF JSON, the binary buffer and a report. Ported: shape, base colours
and textures, skinning, humanoid, vertex morphs. Everything else is counted in
``report["not_ported"]``; nothing is dropped without a record.

How MMD data maps to VRM
------------------------
- Units: 1 PMX unit becomes 0.08 m. MMD defines no unit; 8 cm is the common
  convention (a 158 cm figure is about 20 units tall) and what the viewer uses.
- Axes: PMX is left-handed and faces -Z, VRM 1.0 is right-handed and faces +Z.
  Negating Z does both at once, and turns clockwise front faces
  counter-clockwise, so the vertex order of every triangle is reversed.
- Pose: the arms are turned to the VRM T-pose; vertices, normals and morphs are
  baked. Grants and single-link IK that depend on the arms follow in that pose.
- Hips: MMD's lower body bone pivots at the waist, while VRM wants the hips at
  the crotch with the spine above. The pivot moves between the leg joints, and
  every branch beside the hips (such as the upper body) becomes its child.
- Grants (付与): a full-rate copy of a bone at the same place (the "D" bones) is
  merged into its source; other rates in 0..1 become VRMC_node_constraint
  rotations. Forearm twist bones become leaves that roll with the hand.
- IK: VRM has no IK. Leg IK is dropped (legs move by rotation). A single-link IK
  aiming at another limb becomes an aim constraint.
- SDEF and QDEF fall back to linear blending with the same bones and weights.

VRM 1.0 specification: https://github.com/vrm-c/vrm-specification (CC BY 4.0).
"""

from __future__ import annotations

import json
import math
import re
import sys
import unicodedata
from array import array
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import convert_expressions
import image_png
import pmx_reader as px
from pmx_terms_gate import PmxParseError, Verdict, evaluate_pmx_terms

SCALE = 0.08
RULES_PATH = Path(__file__).resolve().parent / "rules" / "pmx_names.json"
VRM_LICENSE_URL = "https://vrm.dev/licenses/1.0/"
# MMD's default light colour (154/255); lit colour = ambient + diffuse * light.
MMD_LIGHT = 154 / 255
SAME_PLACE = 0.001  # metres
# An aim axis must be X, Y or Z. A goal off that axis is approximated up to this angle.
AIM_LIMIT = math.cos(math.radians(30))

# Which terms name a change this conversion makes, and which words forbid it.
_CHANGES = r"(?:改変|改造|変換|コンバート|VRM化|形式変更)"
_OTHERS = r"(?:再配布|二次配布|配布|転載|商用利用|商用|パーツ流用|パーツ取り|流用|販売|譲渡)"
PROHIBITION = re.compile(
    rf"{_CHANGES}(?:等|など|行為|すること|する行為)*"
    rf"(?:[・、,，/／や及びと\s]+(?:{_CHANGES}|{_OTHERS})(?:等|など|行為)*)*"
    r"\s*(?:は|を|も|[:：…=＝])*\s*(?:一切|全て|すべて|固く|原則|原則として)*\s*"
    r"(?:禁止|厳禁|不可|NG(?![A-Za-z])|お断り|しないで|ご遠慮|おやめ|×)"
    r"|\b(?:no|do\s+not|don'?t|must\s+not|may\s+not|cannot)\s+"
    r"(?:convert|conversions?|modify|modifications?|edit(?:ing|s)?)\b"
    r"|\b(?:conversions?|converting|modifications?|modifying|editing)\b[^.\n]{0,30}?"
    r"\b(?:is|are)\s+(?:strictly\s+)?(?:prohibited|forbidden|not\s+(?:allowed|permitted))",
    re.IGNORECASE,
)

_TORSO = (("spine", "hips"), ("chest", "spine"), ("upperChest", "chest"), ("neck", "upperChest"),
          ("head", "neck"))
_SIDE = (
    ("Eye", "head"), ("Shoulder", "upperChest"), ("UpperArm", "Shoulder"), ("LowerArm", "UpperArm"),
    ("Hand", "LowerArm"), ("UpperLeg", "hips"), ("LowerLeg", "UpperLeg"), ("Foot", "LowerLeg"),
    ("Toes", "Foot"), ("ThumbMetacarpal", "Hand"), ("ThumbProximal", "ThumbMetacarpal"),
    ("ThumbDistal", "ThumbProximal"),
) + tuple(
    pair
    for f in ("Index", "Middle", "Ring", "Little")
    for pair in ((f"{f}Proximal", "Hand"), (f"{f}Intermediate", f"{f}Proximal"),
                 (f"{f}Distal", f"{f}Intermediate"))
)


def _vrm_parents() -> dict[str, str | None]:
    parents: dict[str, str | None] = {"hips": None, **dict(_TORSO)}
    for side in ("left", "right"):
        for name, parent in _SIDE:
            shared = parent in parents
            parents[side + name] = parent if shared else side + parent
    return parents


VRM_PARENT = _vrm_parents()
REQUIRED = ("hips", "spine", "head") + tuple(
    side + name
    for side in ("left", "right")
    for name in ("UpperArm", "LowerArm", "Hand", "UpperLeg", "LowerLeg", "Foot")
)
# These may only exist together with their parent; the others skip missing parents.
NEEDS_PARENT = ("upperChest", "ThumbDistal", "Intermediate", "Distal")

Vec = tuple[float, float, float]
Quat = tuple[float, float, float, float]
IDENTITY: Quat = (0.0, 0.0, 0.0, 1.0)


class PmxConversionError(ValueError):
    """Raised when a PMX model cannot or must not be converted."""


# ---------------------------------------------------------------------------
# Small vector helpers
# ---------------------------------------------------------------------------


def _sub(a: Sequence[float], b: Sequence[float]) -> Vec:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _unit(v: Sequence[float]) -> Vec | None:
    length = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
    return (v[0] / length, v[1] / length, v[2] / length) if length > 1e-9 else None


def _cross(a: Sequence[float], b: Sequence[float]) -> Vec:
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _dot(a: Sequence[float], b: Sequence[float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _quat_mul(a: Quat, b: Quat) -> Quat:
    ax, ay, az, aw = a
    bx, by, bz, bw = b
    return (
        aw * bx + ax * bw + ay * bz - az * by,
        aw * by - ax * bz + ay * bw + az * bx,
        aw * bz + ax * by - ay * bx + az * bw,
        aw * bw - ax * bx - ay * by - az * bz,
    )


def _quat_between(a: Vec, b: Vec) -> Quat:
    """Smallest rotation that turns unit vector a onto unit vector b."""
    w = 1.0 + _dot(a, b)
    if w < 1e-9:  # opposite: half a turn around any perpendicular axis
        axis = _unit(_cross(a, (0.0, 1.0, 0.0))) or _unit(_cross(a, (1.0, 0.0, 0.0)))
        return (*axis, 0.0)
    x, y, z = _cross(a, b)
    n = math.sqrt(x * x + y * y + z * z + w * w)
    return (x / n, y / n, z / n, w / n)


def _quat_scale(q: Quat, rate: float) -> Quat:
    """Rotate by ``rate`` times the angle of q (the short way round)."""
    x, y, z, w = q if q[3] >= 0 else (-q[0], -q[1], -q[2], -q[3])
    s = math.sqrt(x * x + y * y + z * z)
    if s < 1e-12:
        return IDENTITY
    half = math.atan2(s, w) * rate
    k = math.sin(half) / s
    return (x * k, y * k, z * k, math.cos(half))


def _matrix(q: Quat) -> tuple[float, ...]:
    x, y, z, w = q
    return (
        1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w),
        2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w),
        2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y),
    )


def _turn(m: Sequence[float], v: Sequence[float]) -> Vec:
    x, y, z = v
    return (
        m[0] * x + m[1] * y + m[2] * z,
        m[3] * x + m[4] * y + m[5] * z,
        m[6] * x + m[7] * y + m[8] * z,
    )


def _f32(value: float) -> float:
    return array("f", (value,))[0]


# ---------------------------------------------------------------------------
# Terms
# ---------------------------------------------------------------------------


def _check_terms(path: Path, bundled: Sequence[Path | str] | None):
    files = None
    if bundled:
        files = sorted(p for p in path.parent.iterdir() if p.is_file()) + [Path(p) for p in bundled]
    gate = evaluate_pmx_terms(path, bundled_files=files, auto_discover_bundled=True)
    if gate.verdict != Verdict.CONVERTIBLE.value:
        raise PmxConversionError(
            f"terms check: {gate.verdict} ({gate.verdict_ja}). " + " ".join(gate.grounds)
        )
    for record in gate.terms_records:
        found = PROHIBITION.search(record.text)
        if found:
            raise PmxConversionError(
                "the terms forbid converting or modifying the model: "
                f"{Path(record.origin).name}: {' '.join(found.group().split())!r}"
            )
    return gate


def _build_meta(model: px.PmxModel, path: Path, gate, author: str | None) -> dict[str, Any]:
    """VRM meta with the strictest value for everything the tool cannot confirm."""
    info = model.metadata
    lines = [f"Converted from the PMX model {path.name}. The original terms apply first:"]
    for record in gate.terms_records:
        if record.id in gate.terms_ref["record_ids"]:
            lines.append(f"- {Path(record.origin).name} (sha256 {record.sha256})")
    comment = (info.comment_jp or info.comment_en).strip()
    if comment:
        lines += ["", "Comment in the PMX file:", comment.replace("\r\n", "\n")]
    return {
        "name": info.model_name_jp.strip() or info.model_name_en.strip() or path.stem,
        "authors": [author or "Unknown (see the original terms)"],
        "licenseUrl": VRM_LICENSE_URL,
        "thirdPartyLicenses": "\n".join(lines),
        "avatarPermission": "onlyAuthor",
        "allowExcessivelyViolentUsage": False,
        "allowExcessivelySexualUsage": False,
        "commercialUsage": "personalNonProfit",
        "allowPoliticalOrReligiousUsage": False,
        "allowAntisocialOrHateUsage": False,
        "creditNotation": "required",
        "allowRedistribution": False,
        "modification": "prohibited",
    }


# ---------------------------------------------------------------------------
# Skeleton
# ---------------------------------------------------------------------------


def _norm(name: str) -> str:
    return unicodedata.normalize("NFKC", name).strip().casefold()


def load_name_rules(path: Path | str | None = None) -> dict[str, Any]:
    with Path(path or RULES_PATH).open(encoding="utf-8") as fh:
        return json.load(fh)


def map_humanoid(
    bones: Sequence[px.PmxBone], weighted: set[int], rules: dict[str, Any]
) -> dict[str, int]:
    """Find the VRM humanoid bones by name; raises when required bones are missing."""
    by_name: dict[str, int] = {}
    by_english: dict[str, int] = {}
    for i, bone in enumerate(bones):
        by_name.setdefault(_norm(bone.name), i)
        by_english.setdefault(_norm(bone.name_en), i)
    by_english.pop("", None)
    by_name.pop("", None)

    def candidates(vrm: str) -> tuple[str, list[str]]:
        table, side = rules["humanoid"], ""
        if vrm not in table:
            side = "left" if vrm.startswith("left") else "right"
        key = vrm[len(side):]
        names = []
        for pattern in table[key]:
            mark = re.search(r"\{([JEP])\}", pattern)
            marks = rules["sides"][side][mark[1]] if mark else [""]
            names += [_norm(pattern.replace(mark[0], m) if mark else pattern) for m in marks]
        return key, names

    human: dict[str, int] = {}
    for vrm in VRM_PARENT:
        key, names = candidates(vrm)
        for table in (by_name, by_english):
            for name in names:
                index = table.get(name)
                if index is None or index in human.values():
                    continue
                if key in rules["only_if_weighted"] and index not in weighted:
                    continue
                human[vrm] = index
                break
            if vrm in human:
                break
        if vrm in human and vrm.endswith(NEEDS_PARENT) and VRM_PARENT[vrm] not in human:
            del human[vrm]

    missing = [name for name in REQUIRED if name not in human]
    if missing:
        listed = "; ".join(f"{name} ({' / '.join(candidates(name)[1][:3])})" for name in missing)
        raise PmxConversionError(f"required humanoid bones were not found: {listed}")
    return human


class _Skeleton:
    """Bones in VRM space (metres, facing +Z), their T-pose and their VRM structure."""

    def __init__(self, model: px.PmxModel, human: dict[str, int], rules: dict[str, Any]) -> None:
        self.bones = model.bones
        self.human = human
        self.vrm_name = {index: name for name, index in human.items()}
        count = len(self.bones)
        self.rest: list[Vec] = [
            (b.position[0] * SCALE, b.position[1] * SCALE, -b.position[2] * SCALE)
            for b in self.bones
        ]
        self.parent = [b.parent for b in self.bones]
        self.log: dict[str, Any] = {}
        self.grants = {
            i: (b.grant_parent, b.grant_rate)
            for i, b in enumerate(self.bones)
            if b.flags & px.BONE_GRANT_ROTATION and b.grant_parent not in (None, -1, i)
        }
        self.aims = self._find_aims()
        self.world_rotation: list[Quat] = [IDENTITY] * count
        self.position: list[Vec] = list(self.rest)
        self._pose_arms()
        self.posed = list(self.position)  # where the pose puts the bones; skins follow this

        self.merged: dict[int, int] = {}
        # bone -> (kind, source bone, weight, axis)
        self.constraints: dict[int, tuple[str, int, float, str | None]] = {}
        self._fix_hierarchy(rules)
        self._port_grants_and_aims()
        self._move_hips()

    def names(self, indices) -> list[str]:
        return [self.bones[i].name for i in indices]

    def ancestors(self, index: int, parent: list[int] | None = None) -> list[int]:
        parent = parent or self.parent
        out = []
        index = parent[index]
        while index >= 0:
            out.append(index)
            index = parent[index]
        return out

    def human_above(self, index: int) -> int:
        """Nearest humanoid bone at or above the index, or -1."""
        while index >= 0 and index not in self.vrm_name:
            index = self.parent[index]
        return index

    def _find_aims(self) -> dict[int, tuple[int, int]]:
        """Single-link IK whose goal sits on another limb: link -> (goal, effector)."""
        aims = {}
        for goal, bone in enumerate(self.bones):
            if bone.ik is None or len(bone.ik.links) != 1 or bone.ik.target < 0:
                continue
            link = bone.ik.links[0].bone
            if link < 0 or link in self.vrm_name:
                continue
            limb = self.human_above(goal)
            if limb >= 0 and limb not in self.ancestors(link) and link not in self.ancestors(goal):
                aims[link] = (goal, bone.ik.target)
        return aims

    def _evaluation_order(self) -> list[int]:
        """Parents, grant sources and aim goals first. Loops are cut like a missing link."""
        state = bytearray(len(self.bones))
        order = []
        for start in range(len(self.bones)):
            stack = [start]
            while stack:
                index = stack[-1]
                if state[index] == 0:
                    state[index] = 1
                    needs = [self.bones[index].parent]
                    if index in self.grants:
                        needs.append(self.grants[index][0])
                    if index in self.aims:
                        needs.append(self.aims[index][0])
                    stack += [n for n in needs if n >= 0 and state[n] == 0]
                else:
                    stack.pop()
                    if state[index] == 1:
                        state[index] = 2
                        order.append(index)
        return order

    def _pose_arms(self) -> None:
        """Turn arms and hands onto the X axis, with everything that follows them."""
        targets: dict[int, Quat] = {}
        turned = {}
        for side, x in (("left", 1.0), ("right", -1.0)):
            upper, lower, hand = (
                self.human[side + n] for n in ("UpperArm", "LowerArm", "Hand")
            )
            finger = self.human.get(side + "MiddleProximal", self.human.get(side + "IndexProximal"))
            for index, tip in ((upper, lower), (lower, hand), (hand, finger)):
                direction = _unit(_sub(self.rest[tip], self.rest[index])) if tip is not None else None
                if direction is None:
                    # No finger to aim along: the hand keeps the direction of the forearm.
                    if index == hand:
                        targets[hand] = targets[lower]
                        continue
                    raise PmxConversionError(
                        f"bones {self.names([index, tip])} are at the same place; cannot find the arm direction"
                    )
                targets[index] = _quat_between(direction, (x, 0.0, 0.0))
                turned[self.vrm_name[index]] = round(
                    math.degrees(math.acos(max(-1.0, min(1.0, direction[0] * x)))), 2
                )
        self.log["t_pose_degrees"] = turned

        local: list[Quat] = [IDENTITY] * len(self.bones)
        for index in self._evaluation_order():
            up = self.bones[index].parent
            base = self.world_rotation[up] if up >= 0 else IDENTITY
            if up >= 0:
                x, y, z = _turn(_matrix(base), _sub(self.rest[index], self.rest[up]))
                px_, py, pz = self.position[up]
                self.position[index] = (px_ + x, py + y, pz + z)
            world = base
            if index in targets:
                world = targets[index]
            elif index in self.aims:
                goal, effector = self.aims[index]
                old = _unit(_sub(self.rest[effector], self.rest[index]))
                new = _unit(_sub(self.position[goal], self.position[index]))
                if old and new:
                    old = _turn(_matrix(base), old)
                    world = _quat_mul(_quat_between(old, new), base)
            elif index in self.grants:
                source, rate = self.grants[index]
                world = _quat_mul(base, _quat_scale(local[source], rate))
            self.world_rotation[index] = world
            inverse = (-base[0], -base[1], -base[2], base[3])
            local[index] = _quat_mul(inverse, world)

    def _expected_parent(self, vrm: str) -> int:
        name = VRM_PARENT[vrm]
        while name not in self.human:
            name = VRM_PARENT[name]
        return self.human[name]

    def _fix_hierarchy(self, rules: dict[str, Any]) -> None:
        parent = self.parent
        hips = self.human["hips"]
        self.above_hips = set(self.ancestors(hips))
        moved = []
        for index in range(len(parent)):
            if parent[index] in self.above_hips and index not in self.above_hips and index != hips:
                parent[index] = hips
                moved.append(index)
        self.log["moved_under_hips"] = self.names(moved)

        # Forearm twist bones leave the chain, so that the hand can drive them.
        words = tuple(_norm(w) for w in rules["forearm_twist"])
        twists = []
        for side in ("left", "right"):
            lower, hand = self.human[side + "LowerArm"], self.human[side + "Hand"]
            chain = self.ancestors(hand)
            if lower not in chain:
                continue
            between = chain[: chain.index(lower)]
            found = [i for i in between if any(w in _norm(self.bones[i].name) for w in words)]
            if found:
                kept = [i for i in between if i not in found]
                parent[hand] = kept[0] if kept else lower
                for i in found:
                    self.constraints[i] = ("roll", hand, 1.0, "X")
                    while parent[i] in found:
                        parent[i] = parent[parent[i]]
                twists += found
        self.log["forearm_twist"] = self.names(twists)

        fixed = []
        for vrm, index in self.human.items():
            if vrm == "hips":
                continue
            wanted = self._expected_parent(vrm)
            if self.human_above(parent[index]) != wanted:
                parent[index] = wanted
                if index in self.ancestors(wanted):
                    raise PmxConversionError(
                        f"bone {self.bones[index].name!r} is above {self.bones[wanted].name!r}; "
                        "the hierarchy cannot be arranged as a VRM humanoid"
                    )
                fixed.append(index)
        self.log["reparented"] = self.names(fixed)

    def resolve(self, index: int) -> int:
        while index in self.merged:
            index = self.merged[index]
        return index

    def _driver(self, index: int) -> int:
        """Nearest bone above the index that can move in VRM."""
        index = self.parent[index]
        while index >= 0:
            index = self.resolve(index)
            if index in self.vrm_name or index in self.constraints:
                return index
            index = self.parent[index]
        return -1

    def _depends_on(self, index: int, target: int) -> bool:
        seen = set()
        while index in self.constraints and index not in seen:
            seen.add(index)
            index = self.constraints[index][1]
            if index == target:
                return True
        return False

    def _port_grants_and_aims(self) -> None:
        log = {"merged": {}, "constraint": {}, "source_never_moves": [], "rate_not_supported": {},
               "on_humanoid_bone": [], "aim": {}, "aim_not_supported": []}
        self.aim_axes: dict[int, tuple[int, str, Vec]] = {}
        for index in self._evaluation_order():
            name = self.bones[index].name
            if index in self.aims and index not in self.constraints:
                goal, _ = self.aims[index]
                goal = self.resolve(goal)
                offset = _sub(self.position[goal], self.position[index])
                direction = _unit(offset)
                lane = max(range(3), key=lambda k: abs(direction[k])) if direction else 0
                if direction is None or abs(direction[lane]) < AIM_LIMIT:
                    log["aim_not_supported"].append(name)
                    continue
                sign = 1.0 if direction[lane] > 0 else -1.0
                axis = ("Positive" if sign > 0 else "Negative") + "XYZ"[lane]
                point = list(self.position[index])
                point[lane] += sign * math.sqrt(_dot(offset, offset))
                self.constraints[index] = ("aim", goal, 1.0, axis)
                self.aim_axes[index] = (goal, axis, tuple(point))
                log["aim"][name] = self.bones[goal].name
                continue
            if index not in self.grants or index in self.constraints:
                continue
            raw_source, rate = self.grants[index]
            source = self.resolve(raw_source)
            if index in self.vrm_name:
                log["on_humanoid_bone"].append(name)
            elif source not in self.vrm_name and source not in self.constraints:
                log["source_never_moves"].append(name)
            elif not 0.0 < rate <= 1.0 or self._depends_on(source, index) or source == index:
                log["rate_not_supported"][name] = round(rate, 4)
            elif (
                rate > 0.999
                and math.dist(self.position[index], self.position[source]) < SAME_PLACE
                and self._driver(index) == self._driver(source)
                and index not in self.ancestors(source)
            ):
                self.merged[index] = source
                log["merged"][name] = self.bones[source].name
            else:
                kind, axis = "rotation", None
                if source in self.constraints and self.constraints[source][0] == "roll":
                    kind, source, weight, axis = self.constraints[source]
                    rate *= weight
                self.constraints[index] = (kind, source, rate, axis)
                log["constraint"][name] = [kind, self.bones[source].name, round(rate, 4)]
        self.log["grants"] = log
        for index, up in enumerate(self.parent):
            if up >= 0:
                self.parent[index] = self.resolve(up)

    def _move_hips(self) -> None:
        legs = [self.position[self.human[s + "UpperLeg"]] for s in ("left", "right")]
        middle = tuple((a + b) / 2 for a, b in zip(*legs))
        hips = self.human["hips"]
        self.log["hips_pivot"] = {
            "bone": self.bones[hips].name,
            "from": [round(v, 4) for v in self.position[hips]],
            "to": [round(v, 4) for v in middle],
        }
        self.position[hips] = middle

    def weight_target(self, index: int) -> int:
        """Bone that carries the weights of this bone in the VRM."""
        index = self.resolve(index)
        return self.human["hips"] if index in self.above_hips else index


# ---------------------------------------------------------------------------
# Geometry
# ---------------------------------------------------------------------------


class _Buffer:
    """Collects accessors into one GLB buffer."""

    def __init__(self) -> None:
        self.data = bytearray()
        self.views: list[dict[str, Any]] = []
        self.accessors: list[dict[str, Any]] = []

    def view(self, raw: bytes, target: int | None = None) -> int:
        self.data += b"\0" * (-len(self.data) % 4)
        view = {"buffer": 0, "byteOffset": len(self.data), "byteLength": len(raw)}
        if target:
            view["target"] = target
        self.data += raw
        self.views.append(view)
        return len(self.views) - 1

    @staticmethod
    def raw(values: array) -> bytes:
        if sys.byteorder != "little":
            values = array(values.typecode, values)
            values.byteswap()
        return values.tobytes()

    def add(self, values: array, kind: str, component: int, target: int | None = None) -> int:
        size = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4, "MAT4": 16}[kind]
        accessor = {
            "bufferView": self.view(self.raw(values), target),
            "componentType": component,
            "count": len(values) // size,
            "type": kind,
        }
        self.accessors.append(accessor)
        return len(self.accessors) - 1

    def add_indices(self, indices: list[int], count: int) -> int:
        short = count <= 65535
        return self.add(array("H" if short else "I", indices), "SCALAR", 5123 if short else 5125, 34963)

    def bound(self, accessor: int, values: array) -> None:
        self.accessors[accessor]["min"] = [min(values[k::3]) for k in range(3)]
        self.accessors[accessor]["max"] = [max(values[k::3]) for k in range(3)]

    def add_sparse(self, count: int, entries: list[tuple[int, Vec]]) -> int:
        """Morph deltas; vertices that do not move are not stored."""
        entries = sorted(entries) or [(0, (0.0, 0.0, 0.0))]
        short = count <= 65535
        indices = array("H" if short else "I", [i for i, _ in entries])
        values = array("f", [c for _, v in entries for c in v])
        accessor = {
            "componentType": 5126,
            "count": count,
            "type": "VEC3",
            "sparse": {
                "count": len(entries),
                "indices": {
                    "bufferView": self.view(self.raw(indices)),
                    "componentType": 5123 if short else 5125,
                },
                "values": {"bufferView": self.view(self.raw(values))},
            },
        }
        self.accessors.append(accessor)
        self.bound(len(self.accessors) - 1, values)
        if len(entries) < count:
            for key, pick in (("min", min), ("max", max)):
                accessor[key] = [pick(v, 0.0) for v in accessor[key]]
        return len(self.accessors) - 1


def _face_normals(model: px.PmxModel, wanted: set[int]) -> dict[int, list[float]]:
    """Area-weighted normals, in PMX space, for vertices whose stored normal is zero."""
    sums = {i: [0.0, 0.0, 0.0] for i in wanted}
    points, indices = model.positions, model.indices
    for k in range(0, len(indices), 3):
        tri = indices[k : k + 3]
        if wanted.isdisjoint(tri):
            continue
        a, b, c = (points[i] for i in tri)
        normal = _cross(_sub(b, a), _sub(c, a))  # clockwise in left-handed space: outward
        for i in tri:
            if i in sums:
                sums[i] = [s + n for s, n in zip(sums[i], normal)]
    return sums


def _bake_vertices(model: px.PmxModel, skeleton: _Skeleton, report: dict[str, Any]):
    """Vertices in VRM space and T-pose. Also returns the turn matrix of each moved vertex."""
    moves = {}
    for i, q in enumerate(skeleton.world_rotation):
        shift = _sub(skeleton.posed[i], skeleton.rest[i])
        if abs(q[3]) < 1 - 1e-12 or max(map(abs, shift)) > 1e-9:
            m = _matrix(q)
            x, y, z = _turn(m, skeleton.rest[i])
            bx, by, bz = skeleton.posed[i]
            moves[i] = (*m, bx - x, by - y, bz - z)
    still = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0)

    zero = {i for i, n in enumerate(model.normals) if _dot(n, n) < 1e-12}
    replaced = _face_normals(model, zero) if zero else {}
    report["geometry"]["zero_normals_replaced"] = len(zero)

    positions, normals, turns = [], [], {}
    blends: dict[tuple, tuple[float, ...] | None] = {}
    for i, ((x, y, z), normal, deform) in enumerate(
        zip(model.positions, model.normals, model.deforms)
    ):
        if i in replaced:
            normal = replaced[i]
        point = (x * SCALE, y * SCALE, -z * SCALE)
        normal = (normal[0], normal[1], -normal[2])
        if deform not in blends:
            pairs = [(b, w) for b, w in zip(*deform) if b >= 0 and w > 0]
            total = sum(w for _, w in pairs)
            if total <= 0 or not any(b in moves for b, _ in pairs):
                blends[deform] = None
            else:
                rows = [[c * w / total for c in moves.get(b, still)] for b, w in pairs]
                blends[deform] = tuple(map(sum, zip(*rows)))
        m = blends[deform]
        if m is not None:
            x, y, z = _turn(m, point)
            point = (x + m[9], y + m[10], z + m[11])
            normal = _turn(m, normal)
            turns[i] = m
        positions.append(point)
        normals.append(_unit(normal) or (0.0, 0.0, 1.0))
    report["geometry"]["vertices_moved_by_t_pose"] = len(turns)
    return positions, normals, turns


def _skin_weights(model: px.PmxModel, skeleton: _Skeleton, report: dict[str, Any]):
    """Per vertex: up to four (bone, weight) pairs, largest first, adding up to one."""
    counts = Counter()
    cache: dict[tuple, tuple] = {}
    out = []
    hips = skeleton.human["hips"]
    for deform in model.deforms:
        known = cache.get(deform)
        if known is None:
            notes = []
            total: dict[int, float] = {}
            for bone, weight in zip(*deform):
                if abs(weight) < 1e-6:
                    continue
                if bone < 0:
                    notes.append("weight_on_missing_bone")
                elif weight < 0:
                    notes.append("negative_weight")
                else:
                    if bone in skeleton.above_hips:
                        notes.append("moved_to_hips")
                    target = skeleton.weight_target(bone)
                    if target != bone and bone not in skeleton.above_hips:
                        notes.append("moved_to_merged_bone")
                    total[target] = total.get(target, 0.0) + weight
            amount = sum(total.values())
            if not total:
                notes.append("no_weight_bound_to_hips")
                total, amount = {hips: 1.0}, 1.0
            elif abs(amount - 1) > 1e-3:
                notes.append("normalized")
            pairs = sorted(total.items(), key=lambda item: (-item[1], item[0]))
            small = [(b, _f32(w / amount)) for b, w in pairs[1:]]
            first = (pairs[0][0], 1.0 - sum(w for _, w in small))
            known = cache[deform] = ((first, *small), tuple(set(notes)))
        out.append(known[0])
        counts.update(known[1])
    report["geometry"]["weights"] = dict(sorted(counts.items()))
    return out


def _collect_morphs(model: px.PmxModel, report: dict[str, Any]) -> list[tuple[str, dict[int, Vec]]]:
    """Vertex morphs, plus group morphs flattened to their vertex part."""
    skipped: dict[str, list[str]] = {}
    partial = []
    morphs = model.morphs

    def gather(index: int, rate: float, into: dict[int, Vec], path: tuple[int, ...]) -> bool:
        """Add the vertex offsets of a morph; returns False if some part cannot be ported."""
        morph = morphs[index]
        if morph.kind == px.MORPH_VERTEX:
            for vertex, x, y, z in morph.offsets:
                if vertex >= 0:
                    a, b, c = into.get(vertex, (0.0, 0.0, 0.0))
                    into[vertex] = (a + x * rate, b + y * rate, c + z * rate)
            return True
        if morph.kind != px.MORPH_GROUP or index in path:
            return False
        complete = True
        for child, child_rate in morph.offsets:
            if child >= 0:
                complete &= gather(child, rate * child_rate, into, path + (index,))
        return complete

    result = []
    for index, morph in enumerate(morphs):
        offsets: dict[int, Vec] = {}
        complete = gather(index, 1.0, offsets, ())
        offsets = {i: v for i, v in offsets.items() if v != (0.0, 0.0, 0.0)}
        if offsets:
            result.append((morph.name or morph.name_en or f"morph_{index}", offsets))
            if not complete:
                partial.append(morph.name)
        else:
            skipped.setdefault(px.MORPH_NAMES[morph.kind], []).append(morph.name)
    report["morphs"] = {"in_file": len(morphs), "ported": len(result), "group_partly_ported": partial}
    report["not_ported"]["morphs"] = skipped
    return result


# ---------------------------------------------------------------------------
# Materials
# ---------------------------------------------------------------------------


def _name_keys(name: str) -> set[str]:
    """Spellings a file name may have after unpacking a Shift_JIS archive."""
    keys = {_norm(name)}
    for wrong in ("cp437", "cp850", "cp1252", "latin-1"):
        try:
            keys.add(_norm(name.encode(wrong).decode("cp932")))
        except UnicodeError:
            pass
    try:
        keys.add(_norm(name.encode("utf-8", "surrogateescape").decode("cp932")))
    except UnicodeError:
        pass
    return keys


def find_texture(folder: Path, reference: str) -> tuple[Path | None, str | None]:
    """Find a texture inside the model folder. Returns (path, None) or (None, reason)."""
    text = reference.strip().replace("\\", "/")
    if not text or "\0" in text:
        return None, "empty or invalid path"
    parts: list[str] = []
    if text.startswith("/") or re.match(r"[A-Za-z]:", text):
        return None, "path points outside the model folder"
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if not parts:
                return None, "path points outside the model folder"
            parts.pop()
        else:
            parts.append(part)
    current = folder
    for part in parts:
        try:
            entries = list(current.iterdir())
        except OSError:
            return None, "file not found"
        key = _norm(part)
        match = (
            [e for e in entries if e.name == part]
            or [e for e in entries if _norm(e.name) == key]
            or [e for e in entries if key in _name_keys(e.name)]
        )
        if not match:
            return None, "file not found"
        current = min(match)
    if not current.is_file():
        return None, "not a file"
    if folder.resolve() not in current.resolve().parents:  # a link to somewhere else
        return None, "path points outside the model folder"
    return current, None


class _Textures:
    """Embeds each used texture once."""

    def __init__(self, folder: Path, names: list[str], buffer: _Buffer, report: dict[str, Any]) -> None:
        self.folder, self.names, self.buffer = folder, names, buffer
        self.images: list[dict[str, Any]] = []
        self.known: dict[int, tuple[int | None, Any]] = {}
        self.by_path: dict[Path, tuple[int | None, Any]] = {}
        self.log = report["textures"] = {"embedded": [], "converted_to_png": [], "missing": []}

    def get(self, index: int) -> tuple[int | None, Any]:
        """Return (glTF texture index, alpha). Alpha is rows, None (opaque) or "unknown"."""
        if index < 0:
            return None, None
        if index not in self.known:
            self.known[index] = self._load(self.names[index])
        return self.known[index]

    def _load(self, name: str) -> tuple[int | None, Any]:
        path, reason = find_texture(self.folder, name)
        if path is None:
            self.log["missing"].append({"path": name, "reason": reason})
            return None, None
        if path in self.by_path:
            return self.by_path[path]
        data = path.read_bytes()
        kind = image_png.sniff(data, path.name)
        try:
            if kind not in ("png", "jpeg"):
                data = image_png.to_png(data, kind)
                self.log["converted_to_png"].append({"path": name, "from": kind})
                kind = "png"
        except image_png.ImageError as exc:
            self.log["missing"].append({"path": name, "reason": str(exc)})
            self.by_path[path] = (None, None)
            return None, None
        alpha = None
        if kind == "png":
            try:
                alpha = image_png.png_alpha(data)
            except image_png.ImageError as exc:
                alpha = "unknown"
                self.log.setdefault("alpha_not_read", []).append({"path": name, "reason": str(exc)})
        self.images.append(
            {"name": path.stem, "mimeType": f"image/{kind}", "bufferView": self.buffer.view(data)}
        )
        self.log["embedded"].append(name)
        self.by_path[path] = (len(self.images) - 1, alpha)
        return self.by_path[path]


def _alpha_mode(alpha, uvs, triangles: list[int]) -> str:
    """Choose the glTF alpha mode from the texels a material really uses.

    MMD blends everything in material order. glTF viewers sort blended surfaces
    and drop their depth, so blending is used only where half-transparent texels
    are visible; a plain cut-out becomes MASK.
    """
    if alpha is None:
        return "OPAQUE"
    if alpha == "unknown":
        return "BLEND"
    width, height, rows = alpha
    seen = [0, 0, 0]  # clear, half, solid
    for k in range(0, len(triangles), 3):
        (ax, ay), (bx, by), (cx, cy) = (uvs[i] for i in triangles[k : k + 3])
        area = abs((bx - ax) * (cy - ay) - (cx - ax) * (by - ay)) * width * height / 2
        steps = min(12, 2 + int(math.sqrt(area) / 6))
        for i in range(steps + 1):
            for j in range(steps + 1 - i):
                u = ax + ((bx - ax) * i + (cx - ax) * j) / steps
                v = ay + ((by - ay) * i + (cy - ay) * j) / steps
                value = rows[int((v % 1.0) * height) % height][int((u % 1.0) * width) % width]
                seen[0 if value < 16 else 1 if value < 240 else 2] += 1
    total = sum(seen) or 1
    if seen[0] + seen[1] < 0.001 * total:
        return "OPAQUE"
    return "MASK" if seen[1] < 0.1 * total and seen[1] < seen[0] else "BLEND"


def _linear(value: float) -> float:
    value = min(1.0, max(0.0, value))
    return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4


def _build_material(
    material: px.PmxMaterial, index: int, textures: _Textures, uvs, triangles: list[int]
) -> dict[str, Any]:
    texture, alpha = textures.get(material.texture)
    lit = [_linear(a + d * MMD_LIGHT) for a, d in zip(material.ambient, material.diffuse)]
    opacity = min(1.0, max(0.0, material.diffuse[3]))
    pbr: dict[str, Any] = {
        "baseColorFactor": [round(v, 6) for v in lit] + [round(opacity, 6)],
        "metallicFactor": 0.0,
        "roughnessFactor": 1.0,
    }
    if texture is not None:
        pbr["baseColorTexture"] = {"index": texture}
    out: dict[str, Any] = {
        "name": material.name or material.name_en or f"material_{index}",
        "pbrMetallicRoughness": pbr,
    }
    mode = "BLEND" if opacity < 1.0 else _alpha_mode(alpha, uvs, triangles)
    if mode != "OPAQUE":
        out["alphaMode"] = mode
    if material.flags & px.MATERIAL_DOUBLE_SIDED:
        out["doubleSided"] = True
    return out


# ---------------------------------------------------------------------------
# Assembly
# ---------------------------------------------------------------------------


def _build_nodes(skeleton: _Skeleton, used: set[int]):
    """Create one node per kept bone. Returns (nodes, bone -> node, pruned bone names)."""
    keep = set()
    needed = set(used) | set(skeleton.human.values()) | set(skeleton.above_hips)
    needed |= {i for i in skeleton.constraints if i in used or any(
        i in skeleton.ancestors(u) for u in used)}
    needed |= {skeleton.constraints[i][1] for i in needed & set(skeleton.constraints)}
    for index in needed:
        while index >= 0 and index not in keep:
            keep.add(index)
            index = skeleton.parent[index]

    nodes: list[dict[str, Any]] = [{"name": "Root", "children": []}]
    node_of = {index: k for k, index in enumerate(sorted(keep), 1)}
    for index in sorted(keep):
        up = skeleton.parent[index]
        base = skeleton.position[up] if up >= 0 else (0.0, 0.0, 0.0)
        bone = skeleton.bones[index]
        node: dict[str, Any] = {"name": bone.name or bone.name_en or f"bone_{index}"}
        offset = _sub(skeleton.position[index], base)
        if any(offset):
            node["translation"] = list(offset)
        nodes.append(node)
    for index in sorted(keep):  # a child may come before its parent in the file
        up = skeleton.parent[index]
        nodes[node_of[up] if up >= 0 else 0].setdefault("children", []).append(node_of[index])

    for index, (kind, source, weight, axis) in skeleton.constraints.items():
        if index not in keep:
            continue
        source_node = node_of[source]
        body: dict[str, Any] = {"source": source_node, "weight": round(weight, 6)}
        if kind == "roll":
            body["rollAxis"] = axis
        elif kind == "aim":
            _, axis, point = skeleton.aim_axes[index]
            body["aimAxis"] = axis
            if math.dist(point, skeleton.position[source]) > 1e-6:
                # Aim exactly along the axis at rest, so that the rest pose stays put.
                nodes.append(
                    {
                        "name": f"{skeleton.bones[index].name}_aim",
                        "translation": list(_sub(point, skeleton.position[source])),
                    }
                )
                body["source"] = len(nodes) - 1
                nodes[source_node].setdefault("children", []).append(len(nodes) - 1)
        nodes[node_of[index]]["extensions"] = {
            "VRMC_node_constraint": {"specVersion": "1.0", "constraint": {kind: body}}
        }
    pruned = [b.name for i, b in enumerate(skeleton.bones) if i not in keep and i not in skeleton.merged]
    return nodes, node_of, pruned


def _count_not_ported(model: px.PmxModel, pruned: list[str]) -> dict[str, Any]:
    materials, bones = model.materials, model.bones
    return {
        "sphere_textures": [
            {"material": m.name, "texture": model.textures[m.sphere_texture], "mode": m.sphere_mode}
            for m in materials
            if m.sphere_texture >= 0 and m.sphere_mode
        ],
        "toon": [
            {"material": m.name, "toon": f"toon{m.toon + 1:02d}" if m.shared_toon else model.textures[m.toon]}
            for m in materials
            if m.shared_toon or m.toon >= 0
        ],
        "outline_materials": sum(1 for m in materials if m.flags & px.MATERIAL_EDGE),
        "specular_materials": sum(1 for m in materials if any(m.specular)),
        "vertex_color_materials": sum(1 for m in materials if m.flags & px.MATERIAL_VERTEX_COLOR),
        "point_or_line_materials": sum(
            1 for m in materials if m.flags & (px.MATERIAL_POINTS | px.MATERIAL_LINES)
        ),
        "additional_uv_sets": model.additional_uv_count,
        "ik": [b.name for b in bones if b.ik is not None],
        "translation_grants": [b.name for b in bones if b.flags & px.BONE_GRANT_TRANSLATION],
        "bones_without_effect": pruned,
        "rigid_bodies": len(model.rigid_bodies),
        "joints": len(model.joints),
        "soft_bodies": model.soft_body_count,
        "display_frames": len(model.display_frames),
        "unread_bytes": model.trailing_bytes,
    }


def convert_pmx(
    pmx_path: Path | str,
    *,
    bundled_files: Sequence[Path | str] | None = None,
    author: str | None = None,
) -> tuple[dict[str, Any], bytes, dict[str, Any]]:
    """Convert a PMX file to VRM 1.0. Returns (glTF JSON, BIN chunk, report).

    Files next to the PMX are always searched for terms; ``bundled_files`` adds
    more. Raises ``PmxConversionError`` when the terms check does not pass or the
    model cannot become a VRM, and ``PmxParseError`` when the file is malformed.
    """
    path = Path(pmx_path)
    if not path.is_file():
        raise PmxConversionError(f"PMX file not found: {path}")
    gate = _check_terms(path, bundled_files)
    try:
        model = px.read_pmx(path.read_bytes())
    except OSError as exc:
        raise PmxConversionError(f"cannot read {path}: {exc}") from exc
    if not model.indices:
        raise PmxConversionError("the model has no faces")

    kinds = Counter(model.deform_kinds)
    report: dict[str, Any] = {
        "stage": "pmx",
        "experimental": True,
        "source": {
            "file": path.name,
            "pmx_version": model.metadata.version,
            "vertices": len(model.positions),
            "triangles": len(model.indices) // 3,
            "materials": len(model.materials),
            "bones": len(model.bones),
        },
        "terms": gate.to_dict(),
        "geometry": {
            "weight_types": {n: kinds[i] for i, n in enumerate(px.DEFORM_NAMES) if kinds[i]},
            "sdef_to_linear": kinds[px.SDEF],
            "qdef_to_linear": kinds[px.QDEF],
        },
    }
    weighted = {
        b for bones, weights in set(model.deforms) for b, w in zip(bones, weights) if b >= 0 and w > 0
    }
    rules = load_name_rules()
    human = map_humanoid(model.bones, weighted, rules)
    skeleton = _Skeleton(model, human, rules)
    report["skeleton"] = {"humanoid": {n: model.bones[i].name for n, i in human.items()}, **skeleton.log}

    positions, normals, turns = _bake_vertices(model, skeleton, report)
    skin = _skin_weights(model, skeleton, report)
    nodes, node_of, pruned = _build_nodes(skeleton, {b for pairs in set(skin) for b, _ in pairs})
    report["not_ported"] = _count_not_ported(model, pruned)
    moved = report["skeleton"]["moved_under_hips"]
    report["skeleton"]["moved_under_hips"] = [n for n in moved if n not in pruned]
    morphs = _collect_morphs(model, report)

    buffer = _Buffer()
    textures = _Textures(path.parent, model.textures, buffer, report)
    joints = sorted(node_of.values())
    joint_of = {bone: joints.index(node) for bone, node in node_of.items()}
    moving = {v for _, offsets in morphs for v in offsets}

    materials: list[dict[str, Any]] = []
    meshes = {True: [], False: []}  # with and without morphs: only the first pays for them
    places: dict[int, list[tuple[int, int]]] = {}  # vertex -> (primitive, position in it)
    sizes = []
    start = 0
    wide = len(joints) > 256
    for index, material in enumerate(model.materials):
        triangles = list(model.indices[start : start + material.index_count])
        start += material.index_count
        materials.append(_build_material(material, index, textures, model.uvs, triangles))
        if not triangles:
            continue
        order = list(dict.fromkeys(triangles))
        local = {v: k for k, v in enumerate(order)}
        faces = [local[v] for v in triangles]
        faces[1::3], faces[2::3] = faces[2::3], faces[1::3]
        points = array("f", [c for v in order for c in positions[v]])
        bones, weights = array("H" if wide else "B"), array("f")
        for v in order:
            pairs = skin[v]
            gap = 4 - len(pairs)
            bones.extend([joint_of[b] for b, _ in pairs] + [0] * gap)
            weights.extend([w for _, w in pairs] + [0.0] * gap)
        attributes = {
            "POSITION": buffer.add(points, "VEC3", 5126, 34962),
            "NORMAL": buffer.add(array("f", [c for v in order for c in normals[v]]), "VEC3", 5126, 34962),
            "TEXCOORD_0": buffer.add(array("f", [c for v in order for c in model.uvs[v]]), "VEC2", 5126, 34962),
            "JOINTS_0": buffer.add(bones, "VEC4", 5123 if wide else 5121, 34962),
            "WEIGHTS_0": buffer.add(weights, "VEC4", 5126, 34962),
        }
        buffer.bound(attributes["POSITION"], points)
        primitive = {
            "attributes": attributes,
            "indices": buffer.add_indices(faces, len(order)),
            "material": index,
        }
        morphing = not moving.isdisjoint(order)
        if morphing:
            for v, k in local.items():
                if v in moving:
                    places.setdefault(v, []).append((len(meshes[True]), k))
            primitive["targets"] = []
            sizes.append(len(order))
        meshes[morphing].append(primitive)

    kept_names, unused = [], 0
    for name, offsets in morphs:
        per_primitive: list[list[tuple[int, Vec]]] = [[] for _ in sizes]
        for v, (x, y, z) in offsets.items():
            delta = (x * SCALE, y * SCALE, -z * SCALE)
            if v in turns:
                delta = _turn(turns[v], delta)
            for primitive_index, k in places.get(v, ()):
                per_primitive[primitive_index].append((k, delta))
        if not any(per_primitive):
            unused += 1
            continue
        kept_names.append(name)
        for primitive, count, entries in zip(meshes[True], sizes, per_primitive):
            primitive["targets"].append({"POSITION": buffer.add_sparse(count, entries)})
    report["morphs"]["ported"] = len(kept_names)
    report["morphs"]["on_unused_vertices"] = unused

    bind = array("f")
    bone_at = {node: bone for bone, node in node_of.items()}
    for node in joints:
        x, y, z = skeleton.position[bone_at[node]]
        bind.extend((1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, -x, -y, -z, 1))
    gltf: dict[str, Any] = {
        "asset": {"version": "2.0", "generator": "Himorogi PMX to VRM (experimental)"},
        "extensionsUsed": ["VRMC_vrm"],
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": nodes,
        "meshes": [],
        "materials": materials,
        "skins": [
            {"joints": joints, "skeleton": 0, "inverseBindMatrices": buffer.add(bind, "MAT4", 5126)}
        ],
    }
    for morphing, name in ((True, "Face"), (False, "Body")):
        if not meshes[morphing]:
            continue
        mesh: dict[str, Any] = {"name": name, "primitives": meshes[morphing]}
        if morphing:
            mesh["extras"] = {"targetNames": kept_names}
        nodes.append({"name": name, "mesh": len(gltf["meshes"]), "skin": 0})
        gltf["scenes"][0]["nodes"].append(len(nodes) - 1)
        gltf["meshes"].append(mesh)
    if textures.images:
        gltf["images"] = textures.images
        gltf["samplers"] = [{"magFilter": 9729, "minFilter": 9987, "wrapS": 10497, "wrapT": 10497}]
        gltf["textures"] = [{"source": i, "sampler": 0} for i in range(len(textures.images))]
    if any("extensions" in node for node in nodes):
        gltf["extensionsUsed"].append("VRMC_node_constraint")
    gltf["extensions"] = {
        "VRMC_vrm": {
            "specVersion": "1.0",
            "meta": _build_meta(model, path, gate, author),
            "humanoid": {"humanBones": {n: {"node": node_of[i]} for n, i in human.items()}},
        }
    }
    gltf["accessors"], gltf["bufferViews"] = buffer.accessors, buffer.views
    buffer.data += b"\0" * (-len(buffer.data) % 4)
    gltf["buffers"] = [{"byteLength": len(buffer.data)}]
    if kept_names:
        face = len(nodes) - len(gltf["meshes"])
        _add_standard_presets(gltf, kept_names, face, rules, report)
        gltf, report["expressions"] = convert_expressions.map_expressions(gltf)
        _add_custom_expressions(gltf, kept_names, face, report)
    report["alpha_modes"] = {m["name"]: m.get("alphaMode", "OPAQUE") for m in materials}
    return gltf, bytes(buffer.data), report


def _add_standard_presets(
    gltf: dict[str, Any], names: list[str], node: int, rules: dict[str, Any], report: dict[str, Any]
) -> None:
    """Standard MMD morphs win over other names; the general name matching fills the rest."""
    index_of: dict[str, int] = {}
    for index, name in enumerate(names):
        index_of.setdefault(_norm(name), index)
    presets = {}
    for preset, wanted in rules["expression_presets"].items():
        index = next((index_of[n] for n in map(_norm, wanted) if n in index_of), None)
        if index is not None:
            presets[preset] = {"morphTargetBinds": [{"node": node, "index": index, "weight": 1.0}]}
    gltf["extensions"]["VRMC_vrm"]["expressions"] = {"preset": presets}
    report["morphs"]["standard_presets"] = {
        preset: names[entry["morphTargetBinds"][0]["index"]] for preset, entry in presets.items()
    }


def _add_custom_expressions(
    gltf: dict[str, Any], names: list[str], node: int, report: dict[str, Any]
) -> None:
    """Keep every morph usable under its own name, next to the presets that were matched."""
    expressions = gltf["extensions"]["VRMC_vrm"].setdefault("expressions", {})
    custom = expressions.setdefault("custom", {})
    clashes = []
    for index, name in enumerate(names):
        if name in custom or name in convert_expressions.STANDARD_VRM1_PRESETS:
            clashes.append(name)
            continue
        custom[name] = {"morphTargetBinds": [{"node": node, "index": index, "weight": 1.0}]}
    report["morphs"]["custom_expressions"] = len(custom)
    report["morphs"]["name_already_used"] = clashes


def format_summary(report: dict[str, Any]) -> str:
    """Short text for the command line."""
    source, geometry, left = report["source"], report["geometry"], report["not_ported"]
    lines = [
        f"PMX {source['pmx_version']} {source['file']}: {source['vertices']} vertices, "
        f"{source['triangles']} triangles, {source['materials']} materials, {source['bones']} bones",
        f"Humanoid bones: {len(report['skeleton']['humanoid'])}; "
        f"morphs ported: {report['morphs']['ported']} of {report['morphs']['in_file']}",
        f"SDEF / QDEF changed to linear blending: {geometry['sdef_to_linear']} / {geometry['qdef_to_linear']}",
        f"Textures embedded: {len(report['textures']['embedded'])}, "
        f"not found or not readable: {len(report['textures']['missing'])}",
        f"Not ported yet: toon {len(left['toon'])}, sphere {len(left['sphere_textures'])}, "
        f"outline {left['outline_materials']}, rigid bodies {left['rigid_bodies']}, "
        f"joints {left['joints']}, IK {len(left['ik'])}, "
        f"other morphs {sum(map(len, left['morphs'].values()))}",
    ]
    lines += [f"  texture {t['path']}: {t['reason']}" for t in report["textures"]["missing"]]
    lines.append("Usage permissions were set to the strictest values. Check the original terms.")
    return "\n".join(lines) + "\n"


__all__ = ["PmxConversionError", "PmxParseError", "convert_pmx", "format_summary"]
