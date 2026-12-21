"""Automatic VRM 1.0 SpringBone spring generator (initial joint parameters).

Adjacent module to ``convert_rules.py``, ``convert_apply.py``,
``convert_batch.py``, ``convert_twist.py``, ``convert_expressions.py``,
``convert_expressions_v0.py``, ``convert_expression_fill.py``,
``convert_mtoon.py``, ``vrm_lint.py``, and ``convert_annotate.py`` (without
modifying any existing module or its public API).

Takes a glTF 2.0 JSON dictionary, detects secondary sway bone chains (e.g.
hair chains under ``head``, skirt chains under ``hips``, capes/coats,
ribbons/ties, kemonomimi ears/tails, hanging sleeves, accessories), and
generates VRM 1.0 ``VRMC_springBone.springs`` with initial joint parameters
(``stiffness``, ``gravityPower``, ``gravityDir``, ``dragForce``,
``hitRadius``) derived from an external JSON preset file
(default: ``rules/springbone_presets.json``), chain physical length, and
root-to-tip joint hierarchy.

Design guarantees:
- Pure Python standard library only, no network access.
- All parameter presets, length-tier scaling factors, root-to-tip taper
  profiles, clamp bounds, and chain-classification keywords live in an
  external JSON file (never hard-coded in source code) and the values
  actually applied are echoed in the returned generation-rationale report.
- Non-destructive: never mutates the input glTF dict or preset dict, never
  overwrites existing ``springs``, ``colliders``, or ``colliderGroups``,
  and never overwrites input or preset files in file/CLI mode.
- Body chains (torso/spine/neck/head, arms/shoulders/hands/fingers,
  legs/feet/toes, face/eye/jaw bones, twist/helper/IK bones) are NEVER
  assigned springs and are explicitly recorded in the report as excluded
  with clear reasons.
- Invalid glTF or preset inputs fail loudly with ``SpringBoneError``
  subclasses and create no output files in file/CLI mode.
- Out of scope: binary VRM/GLB parsing, Unity visual verification, and
  physics simulation itself.
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import himorogi_overrides

REPORT_SCHEMA_VERSION = 1
PRESET_SCHEMA_VERSIONS = frozenset({1})
DEFAULT_PRESETS_PATH = (
    Path(__file__).resolve().parent / "rules" / "springbone_presets.json"
)

VRM_EXTENSION_NAME = "VRMC_vrm"
SPRING_BONE_EXTENSION_NAME = "VRMC_springBone"
VRM_SPEC_VERSION = "1.0"

_ROUND_DIGITS = 6
_VECTOR_EPS = 1e-12
_LENGTH_EPS = 1e-6

# Standard VRM humanoid bones grouped by anatomical body region.
_HUMANOID_BODY_REGIONS: dict[str, str] = {
    "hips": "torso",
    "spine": "torso",
    "chest": "torso",
    "upperChest": "torso",
    "neck": "torso",
    "head": "torso",
    "leftEye": "face",
    "rightEye": "face",
    "jaw": "face",
    "leftShoulder": "left_arm",
    "leftUpperArm": "left_arm",
    "leftLowerArm": "left_arm",
    "leftHand": "left_arm",
    "rightShoulder": "right_arm",
    "rightUpperArm": "right_arm",
    "rightLowerArm": "right_arm",
    "rightHand": "right_arm",
    "leftUpperLeg": "left_leg",
    "leftLowerLeg": "left_leg",
    "leftFoot": "left_leg",
    "leftToes": "left_leg",
    "rightUpperLeg": "right_leg",
    "rightLowerLeg": "right_leg",
    "rightFoot": "right_leg",
    "rightToes": "right_leg",
}

_FINGER_PREFIXES = ("Thumb", "Index", "Middle", "Ring", "Little")
_FINGER_SEGMENTS = ("Metacarpal", "Proximal", "Intermediate", "Distal")
for _side in ("left", "right"):
    for _finger in _FINGER_PREFIXES:
        for _seg in _FINGER_SEGMENTS:
            if _finger == "Thumb" and _seg == "Intermediate":
                continue
            if _finger != "Thumb" and _seg == "Metacarpal":
                continue
            _HUMANOID_BODY_REGIONS[f"{_side}{_finger}{_seg}"] = f"{_side}_hand"

_FACE_HUMANOID_BONES: frozenset[str] = frozenset({"leftEye", "rightEye", "jaw"})

# Fallback node-name aliases (normalized lowercase alphanumerics) for bare glTF
# files that lack VRMC_vrm / VRM humanoid mappings.
_HUMANOID_BONE_ALIASES: dict[str, tuple[str, ...]] = {
    "hips": ("hips", "pelvis", "hip", "rootbone"),
    "spine": ("spine", "spine1", "spine01"),
    "chest": ("chest", "spine2", "spine02"),
    "upperChest": ("upperchest", "spine3", "spine03"),
    "neck": ("neck", "neck1", "neck01"),
    "head": ("head",),
    "leftEye": ("lefteye", "eyel", "leye", "faceeyel"),
    "rightEye": ("righteye", "eyer", "reye", "faceeyer"),
    "jaw": ("jaw",),
    "leftShoulder": ("leftshoulder", "shoulderl", "lshoulder", "leftclavicle", "claviclel"),
    "rightShoulder": ("rightshoulder", "shoulderr", "rshoulder", "rightclavicle", "clavicler"),
    "leftUpperArm": (
        "leftupperarm",
        "upperarml",
        "lupperarm",
        "leftarm",
        "arml",
        "larm",
    ),
    "leftLowerArm": (
        "leftlowerarm",
        "lowerarml",
        "llowerarm",
        "leftforearm",
        "forearml",
        "lforearm",
        "leftelbow",
        "elbowl",
    ),
    "leftHand": ("lefthand", "handl", "lhand", "leftwrist", "wristl"),
    "rightUpperArm": (
        "rightupperarm",
        "upperarmr",
        "rupperarm",
        "rightarm",
        "armr",
        "rarm",
    ),
    "rightLowerArm": (
        "rightlowerarm",
        "lowerarmr",
        "rlowerarm",
        "rightforearm",
        "forearmr",
        "rforearm",
        "rightelbow",
        "elbowr",
    ),
    "rightHand": ("righthand", "handr", "rhand", "rightwrist", "wristr"),
    "leftUpperLeg": (
        "leftupperleg",
        "upperlegl",
        "lupperleg",
        "leftthigh",
        "thighl",
        "lthigh",
        "leftupleg",
        "uplegl",
    ),
    "leftLowerLeg": (
        "leftlowerleg",
        "lowerlegl",
        "llowerleg",
        "leftshin",
        "shinl",
        "lshin",
        "leftcalf",
        "calfl",
        "leftleg",
        "legl",
    ),
    "leftFoot": ("leftfoot", "footl", "lfoot", "leftankle", "anklel"),
    "leftToes": ("lefttoes", "lefttoe", "toel", "toesl", "ltoe", "ltoes", "lefttoebase"),
    "rightUpperLeg": (
        "rightupperleg",
        "upperlegr",
        "rupperleg",
        "rightthigh",
        "thighr",
        "rthigh",
        "rightupleg",
        "uplegr",
    ),
    "rightLowerLeg": (
        "rightlowerleg",
        "lowerlegr",
        "rlowerleg",
        "rightshin",
        "shinr",
        "rshin",
        "rightcalf",
        "calfr",
        "rightleg",
        "legr",
    ),
    "rightFoot": ("rightfoot", "footr", "rfoot", "rightankle", "ankler"),
    "rightToes": ("righttoes", "righttoe", "toer", "toesr", "rtoe", "rtoes", "righttoebase"),
}

for _side_full, _side_short in (("left", "l"), ("right", "r")):
    for _finger in _FINGER_PREFIXES:
        _fl = _finger.lower()
        _segs = (
            ("Metacarpal", "Proximal", "Distal")
            if _finger == "Thumb"
            else ("Proximal", "Intermediate", "Distal")
        )
        for _idx_1, _seg in enumerate(_segs, start=1):
            _canon = f"{_side_full}{_finger}{_seg}"
            _sl = _seg.lower()
            _HUMANOID_BONE_ALIASES[_canon] = (
                f"{_side_full}{_fl}{_sl}",
                f"{_side_short}{_fl}{_sl}",
                f"{_fl}{_sl}{_side_short}",
                f"{_side_full}{_fl}{_idx_1}",
                f"{_side_short}{_fl}{_idx_1}",
                f"{_fl}{_idx_1}{_side_short}",
                f"{_side_full}hand{_fl}{_idx_1}",
            )

_EXCLUSION_LABELS_JA: dict[str, str] = {
    "body_chain": "対象外（身体ボーンチェーン）",
    "face_bone": "対象外（顔・目・顎ボーン）",
    "helper_or_twist_bone": "対象外（補助・ツイスト・IKボーン）",
    "existing_spring_overlap": "既存あり（既存SpringBoneと重複）",
    "chain_too_short": "対象外（ジョイント数不足）",
    "chain_too_long": "対象外（ジョイント数上限超過）",
    "unclassified_chain": "対象外（プリセット未一致）",
    "branch_container_node": "対象外（分岐グループルート）",
    "category_filtered_out": "対象外（カテゴリフィルタ除外）",
    "non_bone_node": "対象外（非ボーンノード）",
    "override_excluded": "対象外（ユーザー上書きで除外）",
}

_REQUIRED_LENGTH_TIERS: tuple[str, ...] = ("short", "medium", "long")
_REQUIRED_BOUND_KEYS: tuple[str, ...] = (
    "stiffness",
    "gravityPower",
    "dragForce",
    "hitRadius",
)


class SpringBoneError(ValueError):
    """Base exception for VRM SpringBone auto-attach errors."""


class SpringBoneInputError(SpringBoneError):
    """Raised when input glTF JSON or file arguments are invalid."""


class SpringBoneConfigError(SpringBoneError):
    """Raised when external SpringBone preset JSON configuration is invalid."""


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _round_float(value: float) -> float:
    rounded = round(float(value), _ROUND_DIGITS)
    return 0.0 if rounded == 0.0 else rounded


def _clamp(value: float, bounds: Sequence[float]) -> float:
    lo = float(bounds[0])
    hi = float(bounds[1])
    if value < lo:
        return lo
    if value > hi:
        return hi
    return value


def _lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def _normalize_vec3(vec: Sequence[float], label: str) -> tuple[float, float, float]:
    if not isinstance(vec, Sequence) or isinstance(vec, (str, bytes)) or len(vec) != 3:
        raise SpringBoneConfigError(f"'{label}' must be a 3-element numeric array.")
    vals: list[float] = []
    for item in vec:
        if not _is_number(item):
            raise SpringBoneConfigError(
                f"'{label}' must contain only finite numbers, got {item!r}."
            )
        vals.append(float(item))
    norm = math.sqrt(vals[0] * vals[0] + vals[1] * vals[1] + vals[2] * vals[2])
    if norm <= _VECTOR_EPS:
        raise SpringBoneConfigError(f"'{label}' must be a non-zero 3D vector.")
    return (
        _round_float(vals[0] / norm),
        _round_float(vals[1] / norm),
        _round_float(vals[2] / norm),
    )


def _same_path(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return str(a) == str(b)


def _mat4_mul(a: Sequence[float], b: Sequence[float]) -> list[float]:
    out = [0.0] * 16
    for col in range(4):
        c4 = col * 4
        b0 = b[c4]
        b1 = b[c4 + 1]
        b2 = b[c4 + 2]
        b3 = b[c4 + 3]
        for row in range(4):
            out[c4 + row] = (
                a[row] * b0
                + a[4 + row] * b1
                + a[8 + row] * b2
                + a[12 + row] * b3
            )
    return out


def _node_local_matrix(node: Mapping[str, Any]) -> list[float]:
    if "matrix" in node:
        return [float(x) for x in node["matrix"]]

    tx, ty, tz = (
        (float(node["translation"][0]), float(node["translation"][1]), float(node["translation"][2]))
        if "translation" in node
        else (0.0, 0.0, 0.0)
    )
    qx, qy, qz, qw = (
        (
            float(node["rotation"][0]),
            float(node["rotation"][1]),
            float(node["rotation"][2]),
            float(node["rotation"][3]),
        )
        if "rotation" in node
        else (0.0, 0.0, 0.0, 1.0)
    )
    sx, sy, sz = (
        (float(node["scale"][0]), float(node["scale"][1]), float(node["scale"][2]))
        if "scale" in node
        else (1.0, 1.0, 1.0)
    )

    q_norm = math.sqrt(qx * qx + qy * qy + qz * qz + qw * qw)
    if q_norm > _VECTOR_EPS:
        qx, qy, qz, qw = qx / q_norm, qy / q_norm, qz / q_norm, qw / q_norm
    else:
        qx, qy, qz, qw = 0.0, 0.0, 0.0, 1.0

    xx, yy, zz = qx * qx, qy * qy, qz * qz
    xy, xz, yz = qx * qy, qx * qz, qy * qz
    wx, wy, wz = qw * qx, qw * qy, qw * qz

    return [
        (1.0 - 2.0 * (yy + zz)) * sx,
        (2.0 * (xy + wz)) * sx,
        (2.0 * (xz - wy)) * sx,
        0.0,
        (2.0 * (xy - wz)) * sy,
        (1.0 - 2.0 * (xx + zz)) * sy,
        (2.0 * (yz + wx)) * sy,
        0.0,
        (2.0 * (xz + wy)) * sz,
        (2.0 * (yz - wx)) * sz,
        (1.0 - 2.0 * (xx + yy)) * sz,
        0.0,
        tx,
        ty,
        tz,
        1.0,
    ]


def _compute_world_positions(
    nodes: Sequence[Mapping[str, Any]],
    parent_map: Mapping[int, int],
) -> list[tuple[float, float, float]]:
    n_count = len(nodes)
    local_mats = [_node_local_matrix(nd) for nd in nodes]
    world_mats: list[list[float] | None] = [None] * n_count

    def _resolve(idx: int) -> list[float]:
        cached = world_mats[idx]
        if cached is not None:
            return cached
        parent = parent_map.get(idx)
        if parent is None:
            wm = local_mats[idx]
        else:
            wm = _mat4_mul(_resolve(parent), local_mats[idx])
        world_mats[idx] = wm
        return wm

    positions: list[tuple[float, float, float]] = []
    for idx in range(n_count):
        wm = _resolve(idx)
        positions.append((wm[12], wm[13], wm[14]))
    return positions


def _vec3_dist(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    dx = b[0] - a[0]
    dy = b[1] - a[1]
    dz = b[2] - a[2]
    return math.sqrt(dx * dx + dy * dy + dz * dz)


def _require_mapping(obj: Any, path: str) -> Mapping[str, Any]:
    if not isinstance(obj, Mapping):
        raise SpringBoneConfigError(f"Config section '{path}' must be a JSON object.")
    return obj


def _require_string_list(obj: Any, path: str, *, allow_empty: bool = True) -> list[str]:
    if not isinstance(obj, list):
        raise SpringBoneConfigError(f"Config field '{path}' must be a list of strings.")
    out: list[str] = []
    for idx, item in enumerate(obj):
        if not isinstance(item, str) or not item.strip():
            raise SpringBoneConfigError(
                f"Config field '{path}[{idx}]' must be a non-empty string."
            )
        out.append(item)
    if not allow_empty and not out:
        raise SpringBoneConfigError(f"Config field '{path}' must not be empty.")
    return out


def validate_springbone_presets(config: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and normalize a SpringBone preset configuration mapping.

    Does not mutate ``config``. Returns a normalized deep copy.
    """
    if not isinstance(config, Mapping):
        raise SpringBoneConfigError("Presets configuration must be a JSON object.")

    sv = config.get("schema_version")
    if not _is_int(sv) or int(sv) not in PRESET_SCHEMA_VERSIONS:
        raise SpringBoneConfigError(
            f"Unsupported or missing 'schema_version': {sv!r} "
            f"(supported: {sorted(PRESET_SCHEMA_VERSIONS)})."
        )

    raw_bounds = _require_mapping(config.get("bounds"), "bounds")
    bounds: dict[str, list[float]] = {}
    for key in _REQUIRED_BOUND_KEYS:
        val = raw_bounds.get(key)
        if not isinstance(val, list) or len(val) != 2:
            raise SpringBoneConfigError(
                f"Config field 'bounds.{key}' must be a [min, max] numeric pair."
            )
        lo_raw, hi_raw = val[0], val[1]
        if not _is_number(lo_raw) or not _is_number(hi_raw):
            raise SpringBoneConfigError(
                f"Config field 'bounds.{key}' must contain finite numbers."
            )
        lo, hi = float(lo_raw), float(hi_raw)
        if lo < 0.0 or lo > hi:
            raise SpringBoneConfigError(
                f"Config field 'bounds.{key}' must satisfy 0 <= min <= max, got [{lo}, {hi}]."
            )
        if key == "dragForce" and hi > 1.0:
            raise SpringBoneConfigError(
                f"Config field 'bounds.dragForce' upper bound must be <= 1.0, got {hi}."
            )
        bounds[key] = [lo, hi]

    raw_det = _require_mapping(config.get("detection"), "detection")
    min_joints = raw_det.get("min_chain_joints")
    max_joints = raw_det.get("max_chain_joints")
    if not _is_int(min_joints) or int(min_joints) < 2:
        raise SpringBoneConfigError(
            f"Config field 'detection.min_chain_joints' must be an integer >= 2, got {min_joints!r}."
        )
    if not _is_int(max_joints) or int(max_joints) < int(min_joints):
        raise SpringBoneConfigError(
            f"Config field 'detection.max_chain_joints' must be an integer >= min_chain_joints, got {max_joints!r}."
        )
    link_cg = raw_det.get("link_existing_collider_groups", True)
    if not isinstance(link_cg, bool):
        raise SpringBoneConfigError(
            "Config field 'detection.link_existing_collider_groups' must be a boolean."
        )

    body_kw = _require_string_list(raw_det.get("body_name_keywords"), "detection.body_name_keywords")
    face_kw = _require_string_list(raw_det.get("face_name_keywords"), "detection.face_name_keywords")
    helper_kw = _require_string_list(raw_det.get("helper_name_keywords"), "detection.helper_name_keywords")

    cat_order = _require_string_list(
        raw_det.get("category_order"), "detection.category_order", allow_empty=False
    )
    if len(set(cat_order)) != len(cat_order):
        raise SpringBoneConfigError("Config field 'detection.category_order' contains duplicate entries.")

    raw_cat_rules = _require_mapping(raw_det.get("category_rules"), "detection.category_rules")
    cat_rules: dict[str, dict[str, Any]] = {}
    for cat in cat_order:
        rule_raw = _require_mapping(raw_cat_rules.get(cat), f"detection.category_rules.{cat}")
        anchors = _require_string_list(
            rule_raw.get("anchor_humanoid_bones", []),
            f"detection.category_rules.{cat}.anchor_humanoid_bones",
        )
        keywords = _require_string_list(
            rule_raw.get("name_keywords", []),
            f"detection.category_rules.{cat}.name_keywords",
        )
        allow_anchor_only = rule_raw.get("allow_anchor_only_fallback", False)
        allow_kw_no_anchor = rule_raw.get("allow_keyword_without_anchor", True)
        if not isinstance(allow_anchor_only, bool):
            raise SpringBoneConfigError(
                f"Config field 'detection.category_rules.{cat}.allow_anchor_only_fallback' must be boolean."
            )
        if not isinstance(allow_kw_no_anchor, bool):
            raise SpringBoneConfigError(
                f"Config field 'detection.category_rules.{cat}.allow_keyword_without_anchor' must be boolean."
            )
        cat_rules[cat] = {
            "anchor_humanoid_bones": anchors,
            "name_keywords": keywords,
            "allow_anchor_only_fallback": allow_anchor_only,
            "allow_keyword_without_anchor": allow_kw_no_anchor,
            "basis": str(rule_raw.get("basis", "")),
        }

    raw_tiers = _require_mapping(config.get("length_tiers"), "length_tiers")
    length_tiers: dict[str, dict[str, Any]] = {}
    prev_len_limit = 0.0
    prev_jt_limit = 0
    for tier_name in _REQUIRED_LENGTH_TIERS:
        tr = _require_mapping(raw_tiers.get(tier_name), f"length_tiers.{tier_name}")
        max_len = tr.get("max_length_m")
        max_jt = tr.get("max_joints_fallback")
        if tier_name != "long":
            if not _is_number(max_len) or float(max_len) <= prev_len_limit:
                raise SpringBoneConfigError(
                    f"Config field 'length_tiers.{tier_name}.max_length_m' must be > {prev_len_limit}."
                )
            prev_len_limit = float(max_len)
            if not _is_int(max_jt) or int(max_jt) <= prev_jt_limit:
                raise SpringBoneConfigError(
                    f"Config field 'length_tiers.{tier_name}.max_joints_fallback' must be an int > {prev_jt_limit}."
                )
            prev_jt_limit = int(max_jt)
        else:
            if max_len is not None and (not _is_number(max_len) or float(max_len) <= prev_len_limit):
                raise SpringBoneConfigError(
                    "Config field 'length_tiers.long.max_length_m' must be null or > medium.max_length_m."
                )
            if max_jt is not None and (not _is_int(max_jt) or int(max_jt) <= prev_jt_limit):
                raise SpringBoneConfigError(
                    "Config field 'length_tiers.long.max_joints_fallback' must be null or > medium.max_joints_fallback."
                )

        scales: dict[str, float] = {}
        for skey in ("stiffness_scale", "gravity_scale", "drag_scale", "hit_radius_scale"):
            sval = tr.get(skey)
            if not _is_number(sval) or float(sval) < 0.0:
                raise SpringBoneConfigError(
                    f"Config field 'length_tiers.{tier_name}.{skey}' must be a finite number >= 0."
                )
            scales[skey] = float(sval)

        length_tiers[tier_name] = {
            "max_length_m": float(max_len) if max_len is not None else None,
            "max_joints_fallback": int(max_jt) if max_jt is not None else None,
            **scales,
            "basis": str(tr.get("basis", "")),
        }

    raw_presets = _require_mapping(config.get("presets"), "presets")
    presets: dict[str, dict[str, Any]] = {}
    for cat in cat_order:
        p = _require_mapping(raw_presets.get(cat), f"presets.{cat}")
        p_vals: dict[str, Any] = {}
        for pkey in ("stiffness", "gravityPower", "dragForce", "hitRadius"):
            pval = p.get(pkey)
            if not _is_number(pval):
                raise SpringBoneConfigError(
                    f"Config field 'presets.{cat}.{pkey}' must be a finite number."
                )
            fval = float(pval)
            lo, hi = bounds[pkey]
            if fval < lo or fval > hi:
                raise SpringBoneConfigError(
                    f"Config field 'presets.{cat}.{pkey}'={fval} is outside bounds [{lo}, {hi}]."
                )
            p_vals[pkey] = fval

        gdir = _normalize_vec3(p.get("gravityDir"), f"presets.{cat}.gravityDir")
        p_vals["gravityDir"] = list(gdir)

        raw_prof = _require_mapping(p.get("joint_profile"), f"presets.{cat}.joint_profile")
        prof: dict[str, float] = {}
        for rkey in (
            "stiffness_tip_ratio",
            "gravity_tip_ratio",
            "drag_tip_ratio",
            "hit_radius_tip_ratio",
        ):
            rval = raw_prof.get(rkey)
            if not _is_number(rval) or float(rval) < 0.0:
                raise SpringBoneConfigError(
                    f"Config field 'presets.{cat}.joint_profile.{rkey}' must be a finite number >= 0."
                )
            prof[rkey] = float(rval)
        p_vals["joint_profile"] = prof

        p_vals["collider_group_regions"] = _require_string_list(
            p.get("collider_group_regions", []),
            f"presets.{cat}.collider_group_regions",
        )
        p_vals["basis"] = str(p.get("basis", ""))
        presets[cat] = p_vals

    return {
        "schema_version": int(sv),
        "description": str(config.get("description", "")),
        "bounds": bounds,
        "detection": {
            "min_chain_joints": int(min_joints),
            "max_chain_joints": int(max_joints),
            "link_existing_collider_groups": link_cg,
            "body_name_keywords": body_kw,
            "face_name_keywords": face_kw,
            "helper_name_keywords": helper_kw,
            "category_order": cat_order,
            "category_rules": cat_rules,
        },
        "length_tiers": length_tiers,
        "presets": presets,
    }


def load_springbone_presets(
    presets_path: str | Path | None = None,
) -> dict[str, Any]:
    """Load and validate external SpringBone parameter presets JSON."""
    path = Path(presets_path) if presets_path is not None else DEFAULT_PRESETS_PATH
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SpringBoneConfigError(
            f"Failed to read SpringBone presets file '{path}': {exc}"
        ) from exc
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise SpringBoneConfigError(
            f"Invalid JSON in SpringBone presets file '{path}': {exc}"
        ) from exc
    return validate_springbone_presets(parsed)


# ---------------------------------------------------------------------------
# glTF input validation & hierarchy extraction
# ---------------------------------------------------------------------------


def _validate_gltf_input(
    gltf: Any,
) -> tuple[list[Mapping[str, Any]], dict[int, int], dict[int, list[int]]]:
    """Validate glTF JSON dict structure and return (nodes, parent_map, children_map)."""
    if not isinstance(gltf, Mapping):
        raise SpringBoneInputError(
            f"Input glTF must be a JSON object (dict), got {type(gltf).__name__}."
        )

    asset = gltf.get("asset")
    if (
        not isinstance(asset, Mapping)
        or not isinstance(asset.get("version"), str)
        or not asset["version"].strip()
    ):
        raise SpringBoneInputError(
            "Input glTF must contain an 'asset' object with a non-empty string 'version'."
        )

    nodes = gltf.get("nodes")
    if not isinstance(nodes, list) or len(nodes) == 0:
        raise SpringBoneInputError(
            "Input glTF must contain a non-empty 'nodes' array."
        )

    n_count = len(nodes)
    parent_map: dict[int, int] = {}
    children_map: dict[int, list[int]] = {i: [] for i in range(n_count)}

    for idx, node in enumerate(nodes):
        if not isinstance(node, Mapping):
            raise SpringBoneInputError(
                f"glTF nodes[{idx}] must be an object, got {type(node).__name__}."
            )

        if "translation" in node:
            tr = node["translation"]
            if not isinstance(tr, list) or len(tr) != 3 or not all(_is_number(v) for v in tr):
                raise SpringBoneInputError(
                    f"glTF nodes[{idx}].translation must be a 3-element finite numeric array."
                )
        if "rotation" in node:
            rot = node["rotation"]
            if not isinstance(rot, list) or len(rot) != 4 or not all(_is_number(v) for v in rot):
                raise SpringBoneInputError(
                    f"glTF nodes[{idx}].rotation must be a 4-element finite numeric array."
                )
        if "scale" in node:
            sc = node["scale"]
            if not isinstance(sc, list) or len(sc) != 3 or not all(_is_number(v) for v in sc):
                raise SpringBoneInputError(
                    f"glTF nodes[{idx}].scale must be a 3-element finite numeric array."
                )
        if "matrix" in node:
            mat = node["matrix"]
            if not isinstance(mat, list) or len(mat) != 16 or not all(_is_number(v) for v in mat):
                raise SpringBoneInputError(
                    f"glTF nodes[{idx}].matrix must be a 16-element finite numeric array."
                )

        if "children" in node:
            ch = node["children"]
            if not isinstance(ch, list):
                raise SpringBoneInputError(
                    f"glTF nodes[{idx}].children must be a list of node indices."
                )
            seen_local: set[int] = set()
            for c_pos, child_idx in enumerate(ch):
                if not _is_int(child_idx):
                    raise SpringBoneInputError(
                        f"glTF nodes[{idx}].children[{c_pos}] must be an integer, got {child_idx!r}."
                    )
                ci = int(child_idx)
                if ci < 0 or ci >= n_count:
                    raise SpringBoneInputError(
                        f"glTF nodes[{idx}].children[{c_pos}]={ci} is out of range [0, {n_count - 1}]."
                    )
                if ci == idx:
                    raise SpringBoneInputError(
                        f"glTF nodes[{idx}] cannot list itself as a child."
                    )
                if ci in seen_local:
                    raise SpringBoneInputError(
                        f"glTF nodes[{idx}].children contains duplicate child index {ci}."
                    )
                seen_local.add(ci)
                if ci in parent_map:
                    raise SpringBoneInputError(
                        f"glTF node {ci} has multiple parents ({parent_map[ci]} and {idx})."
                    )
                parent_map[ci] = idx
                children_map[idx].append(ci)

    state = [0] * n_count
    for start in range(n_count):
        if state[start] != 0:
            continue
        curr: int | None = start
        path_nodes: list[int] = []
        while curr is not None and state[curr] == 0:
            state[curr] = 1
            path_nodes.append(curr)
            curr = parent_map.get(curr)
        if curr is not None and state[curr] == 1:
            raise SpringBoneInputError(
                f"glTF node hierarchy contains a cycle involving node {curr}."
            )
        for pn in path_nodes:
            state[pn] = 2

    if "extensions" in gltf:
        exts = gltf["extensions"]
        if not isinstance(exts, Mapping):
            raise SpringBoneInputError("glTF 'extensions' must be an object.")
        if SPRING_BONE_EXTENSION_NAME in exts:
            sb = exts[SPRING_BONE_EXTENSION_NAME]
            if not isinstance(sb, Mapping):
                raise SpringBoneInputError(
                    f"glTF extensions.{SPRING_BONE_EXTENSION_NAME} must be an object."
                )
            for list_key in ("springs", "colliders", "colliderGroups"):
                if list_key in sb and not isinstance(sb[list_key], list):
                    raise SpringBoneInputError(
                        f"glTF extensions.{SPRING_BONE_EXTENSION_NAME}.{list_key} must be a list."
                    )

    return nodes, parent_map, children_map


# ---------------------------------------------------------------------------
# Name normalization & humanoid bone resolution
# ---------------------------------------------------------------------------


_RIG_PREFIX_RE = re.compile(
    r"^(?:mixamorig\d*[:_]?|armature[:_]|bip\d*[\s_:-]*|valvebiped[\s_.:-]*)",
    re.IGNORECASE,
)
_VROID_BIP_RE = re.compile(r"^j_bip_([clr])_(.+)$", re.IGNORECASE)
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_SPLIT_NON_WORD_RE = re.compile(r"[^0-9a-zA-Z\u3040-\u30ff\u4e00-\u9fff]+")


def _normalize_humanoid_alias(raw_name: str) -> str:
    s = raw_name.strip()
    m_vroid = _VROID_BIP_RE.match(s)
    if m_vroid:
        side = m_vroid.group(1).lower()
        rest = re.sub(r"[^0-9a-zA-Z]+", "", m_vroid.group(2)).lower()
        if side == "l":
            return f"left{rest}"
        if side == "r":
            return f"right{rest}"
        return rest

    s = _RIG_PREFIX_RE.sub("", s)
    return re.sub(r"[^0-9a-zA-Z]+", "", s).lower()


def _tokenize_bone_name(raw_name: str) -> tuple[list[str], str]:
    """Return (tokens, compact_lower) for token-aware keyword matching."""
    s = raw_name.strip()
    if not s:
        return [], ""

    expanded = _CAMEL_BOUNDARY_RE.sub(" ", s)
    parts = [p for p in _SPLIT_NON_WORD_RE.split(expanded) if p]
    tokens: list[str] = []
    for part in parts:
        low = part.lower()
        alpha_only = re.sub(r"\d+$", "", low)
        tokens.append(low)
        if alpha_only and alpha_only != low:
            tokens.append(alpha_only)
    low_full = s.lower()
    if low_full.startswith("j_bip"):
        tokens.append("j_bip")
    if low_full.startswith("j_sec"):
        tokens.append("j_sec")

    compact = re.sub(r"[^0-9a-z\u3040-\u30ff\u4e00-\u9fff]+", "", low_full)
    dedup: list[str] = []
    seen: set[str] = set()
    for tok in tokens:
        if tok not in seen:
            seen.add(tok)
            dedup.append(tok)
    return dedup, compact


def _keyword_matches(keyword: str, tokens: Sequence[str], compact: str) -> bool:
    kw_low = keyword.lower().strip()
    if not kw_low:
        return False
    if any("\u3040" <= ch <= "\u9fff" for ch in kw_low):
        return kw_low in compact

    kw_compact = re.sub(r"[^0-9a-z]+", "", kw_low)
    if kw_low in tokens or kw_compact in tokens:
        return True
    if len(kw_compact) >= 5 and kw_compact in compact:
        return True
    return False


def _find_matching_keywords(
    keywords: Sequence[str],
    names: Sequence[str],
) -> list[str]:
    matched: list[str] = []
    seen: set[str] = set()
    parsed = [_tokenize_bone_name(n) for n in names]
    for kw in keywords:
        if kw in seen:
            continue
        for tokens, compact in parsed:
            if _keyword_matches(kw, tokens, compact):
                matched.append(kw)
                seen.add(kw)
                break
    return matched


def _resolve_humanoid_bones(
    gltf: Mapping[str, Any],
    nodes: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, int], dict[int, str], str]:
    """Resolve humanoid bone -> node index mapping (VRMC_vrm > VRM > aliases)."""
    n_count = len(nodes)
    bone_to_node: dict[str, int] = {}
    sources: list[str] = []

    exts = gltf.get("extensions") if isinstance(gltf.get("extensions"), Mapping) else {}

    vrm1 = exts.get(VRM_EXTENSION_NAME)
    if isinstance(vrm1, Mapping):
        hum = vrm1.get("humanoid")
        if isinstance(hum, Mapping) and isinstance(hum.get("humanBones"), Mapping):
            added = False
            for bone_name, entry in hum["humanBones"].items():
                if not isinstance(bone_name, str) or not isinstance(entry, Mapping):
                    continue
                n_idx = entry.get("node")
                if _is_int(n_idx) and 0 <= int(n_idx) < n_count:
                    bone_to_node[bone_name] = int(n_idx)
                    added = True
            if added:
                sources.append("VRMC_vrm")

    if not bone_to_node:
        vrm0 = exts.get("VRM")
        if isinstance(vrm0, Mapping):
            hum0 = vrm0.get("humanoid")
            if isinstance(hum0, Mapping) and isinstance(hum0.get("humanBones"), list):
                added = False
                for entry in hum0["humanBones"]:
                    if not isinstance(entry, Mapping):
                        continue
                    bone_name = entry.get("bone")
                    n_idx = entry.get("node")
                    if (
                        isinstance(bone_name, str)
                        and _is_int(n_idx)
                        and 0 <= int(n_idx) < n_count
                    ):
                        bone_to_node[bone_name] = int(n_idx)
                        added = True
                if added:
                    sources.append("VRM")

    alias_to_canon: dict[str, str] = {}
    for canon, aliases in _HUMANOID_BONE_ALIASES.items():
        for al in aliases:
            alias_to_canon[al] = canon

    used_nodes = set(bone_to_node.values())
    alias_added = False
    for n_idx, node in enumerate(nodes):
        if n_idx in used_nodes:
            continue
        raw_name = node.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            continue
        norm = _normalize_humanoid_alias(raw_name)
        canon = alias_to_canon.get(norm)
        if canon is not None and canon not in bone_to_node:
            bone_to_node[canon] = n_idx
            used_nodes.add(n_idx)
            alias_added = True
    if alias_added:
        sources.append("node_name_alias")

    node_to_bone: dict[int, str] = {n: b for b, n in bone_to_node.items()}
    source_str = "+".join(sources) if sources else "none"
    return bone_to_node, node_to_bone, source_str


def _node_label(nodes: Sequence[Mapping[str, Any]], idx: int) -> str:
    if 0 <= idx < len(nodes):
        raw = nodes[idx].get("name")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return f"node_{idx}"


def _collect_subtree(
    roots: Sequence[int],
    children_map: Mapping[int, list[int]],
) -> list[int]:
    out: list[int] = []
    seen: set[int] = set()
    stack = list(reversed(roots))
    while stack:
        curr = stack.pop()
        if curr in seen:
            continue
        seen.add(curr)
        out.append(curr)
        for ch in reversed(children_map.get(curr, [])):
            if ch not in seen:
                stack.append(ch)
    return out


def _inspect_existing_springbone(
    gltf: Mapping[str, Any],
    nodes: Sequence[Mapping[str, Any]],
    children_map: Mapping[int, list[int]],
    node_to_bone: Mapping[int, str],
) -> dict[str, Any]:
    """Read existing springs, colliders, and colliderGroups without mutating."""
    n_count = len(nodes)
    exts = gltf.get("extensions") if isinstance(gltf.get("extensions"), Mapping) else {}
    sb = exts.get(SPRING_BONE_EXTENSION_NAME)
    sb_map = sb if isinstance(sb, Mapping) else {}

    existing_springs_raw = sb_map.get("springs") if isinstance(sb_map.get("springs"), list) else []
    existing_colliders_raw = (
        sb_map.get("colliders") if isinstance(sb_map.get("colliders"), list) else []
    )
    existing_cgroups_raw = (
        sb_map.get("colliderGroups")
        if isinstance(sb_map.get("colliderGroups"), list)
        else []
    )

    covered_nodes: dict[int, list[str]] = {}
    preserved_springs: list[dict[str, Any]] = []

    for sp_idx, sp in enumerate(existing_springs_raw):
        if not isinstance(sp, Mapping):
            continue
        sp_name = str(sp.get("name", f"existing_spring_{sp_idx}"))
        sp_nodes: list[int] = []
        joints = sp.get("joints") if isinstance(sp.get("joints"), list) else []
        for jt in joints:
            if isinstance(jt, Mapping) and _is_int(jt.get("node")):
                ni = int(jt["node"])
                if 0 <= ni < n_count:
                    sp_nodes.append(ni)
                    covered_nodes.setdefault(ni, []).append(
                        f"VRMC_springBone.springs[{sp_idx}] ({sp_name})"
                    )
        preserved_springs.append(
            {
                "spring_index": sp_idx,
                "name": sp_name,
                "source": SPRING_BONE_EXTENSION_NAME,
                "nodes": sp_nodes,
                "node_names": [_node_label(nodes, ni) for ni in sp_nodes],
                "status": "existing",
                "status_label_ja": "既存あり",
                "reason": "Existing VRMC_springBone spring preserved without modification.",
            }
        )

    vrm0 = exts.get("VRM")
    if isinstance(vrm0, Mapping):
        sec0 = vrm0.get("secondaryAnimation")
        if isinstance(sec0, Mapping) and isinstance(sec0.get("boneGroups"), list):
            for bg_idx, bg in enumerate(sec0["boneGroups"]):
                if not isinstance(bg, Mapping):
                    continue
                bg_name = str(bg.get("comment") or f"vrm0_boneGroup_{bg_idx}")
                raw_bones = bg.get("bones") if isinstance(bg.get("bones"), list) else []
                roots = [int(b) for b in raw_bones if _is_int(b) and 0 <= int(b) < n_count]
                sub_nodes = _collect_subtree(roots, children_map)
                for ni in sub_nodes:
                    covered_nodes.setdefault(ni, []).append(
                        f"VRM.secondaryAnimation.boneGroups[{bg_idx}] ({bg_name})"
                    )
                if sub_nodes:
                    preserved_springs.append(
                        {
                            "spring_index": bg_idx,
                            "name": bg_name,
                            "source": "VRM.secondaryAnimation",
                            "nodes": sub_nodes,
                            "node_names": [_node_label(nodes, ni) for ni in sub_nodes],
                            "status": "existing",
                            "status_label_ja": "既存あり",
                            "reason": "Existing VRM 0.x secondaryAnimation boneGroup preserved without modification.",
                        }
                    )

    region_to_cg_indices: dict[str, list[int]] = {}
    for cg_idx, cg in enumerate(existing_cgroups_raw):
        if not isinstance(cg, Mapping):
            continue
        regions: set[str] = set()
        cg_name = str(cg.get("name", "")).lower()
        if "torso" in cg_name or "chest" in cg_name or "hips" in cg_name or "body" in cg_name:
            regions.add("torso")
        if "left_arm" in cg_name or "leftarm" in cg_name or "l_arm" in cg_name:
            regions.add("left_arm")
        if "right_arm" in cg_name or "rightarm" in cg_name or "r_arm" in cg_name:
            regions.add("right_arm")
        if "left_leg" in cg_name or "leftleg" in cg_name or "l_leg" in cg_name:
            regions.add("left_leg")
        if "right_leg" in cg_name or "rightleg" in cg_name or "r_leg" in cg_name:
            regions.add("right_leg")
        if "head" in cg_name:
            regions.add("head")

        c_indices = cg.get("colliders") if isinstance(cg.get("colliders"), list) else []
        for ci in c_indices:
            if not _is_int(ci) or not (0 <= int(ci) < len(existing_colliders_raw)):
                continue
            col = existing_colliders_raw[int(ci)]
            if not isinstance(col, Mapping) or not _is_int(col.get("node")):
                continue
            c_node = int(col["node"])
            hbone = node_to_bone.get(c_node)
            if hbone == "head":
                regions.add("head")
            elif hbone in _HUMANOID_BODY_REGIONS:
                reg = _HUMANOID_BODY_REGIONS[hbone]
                if reg in ("torso", "left_arm", "right_arm", "left_leg", "right_leg"):
                    regions.add(reg)
                elif reg == "left_hand":
                    regions.add("left_arm")
                elif reg == "right_hand":
                    regions.add("right_arm")

        for reg in sorted(regions):
            region_to_cg_indices.setdefault(reg, []).append(cg_idx)

    return {
        "existing_spring_count_v1": len(existing_springs_raw),
        "existing_collider_count": len(existing_colliders_raw),
        "existing_collider_group_count": len(existing_cgroups_raw),
        "covered_nodes": covered_nodes,
        "preserved_springs": preserved_springs,
        "region_to_cg_indices": region_to_cg_indices,
    }


# ---------------------------------------------------------------------------
# Node role classification & chain extraction
# ---------------------------------------------------------------------------


def _collect_skin_joint_nodes(gltf: Mapping[str, Any], n_count: int) -> set[int]:
    joints: set[int] = set()
    skins = gltf.get("skins")
    if isinstance(skins, list):
        for sk in skins:
            if not isinstance(sk, Mapping):
                continue
            if _is_int(sk.get("skeleton")) and 0 <= int(sk["skeleton"]) < n_count:
                joints.add(int(sk["skeleton"]))
            jlist = sk.get("joints")
            if isinstance(jlist, list):
                for j in jlist:
                    if _is_int(j) and 0 <= int(j) < n_count:
                        joints.add(int(j))
    return joints


def _classify_nodes(
    gltf: Mapping[str, Any],
    nodes: Sequence[Mapping[str, Any]],
    children_map: Mapping[int, list[int]],
    node_to_bone: Mapping[int, str],
    det_cfg: Mapping[str, Any],
    *,
    forced_candidate_root_names: frozenset[str] = frozenset(),
) -> dict[int, str]:
    """Classify each node into a structural role."""
    n_count = len(nodes)
    skin_joints = _collect_skin_joint_nodes(gltf, n_count)
    body_kw = det_cfg["body_name_keywords"]
    face_kw = det_cfg["face_name_keywords"]
    helper_kw = det_cfg["helper_name_keywords"]

    all_sway_kw: list[str] = []
    for cat in det_cfg["category_order"]:
        all_sway_kw.extend(det_cfg["category_rules"][cat]["name_keywords"])

    forced_nodes: set[int] = set()
    if forced_candidate_root_names:
        for idx in range(n_count):
            if idx in node_to_bone:
                continue
            if _node_label(nodes, idx) in forced_candidate_root_names:
                stack = [idx]
                while stack:
                    curr = stack.pop()
                    if curr in forced_nodes or curr in node_to_bone:
                        continue
                    forced_nodes.add(curr)
                    for ch in children_map.get(curr, []):
                        if ch not in forced_nodes and ch not in node_to_bone:
                            stack.append(ch)

    roles: dict[int, str] = {}
    for idx, node in enumerate(nodes):
        hbone = node_to_bone.get(idx)
        if hbone is not None:
            if hbone in _FACE_HUMANOID_BONES:
                roles[idx] = "face_bone"
            else:
                roles[idx] = "body_bone"
            continue

        if "camera" in node or "light" in node:
            roles[idx] = "non_bone_node"
            continue

        if "mesh" in node and idx not in skin_joints and not children_map.get(idx):
            roles[idx] = "non_bone_node"
            continue

        name = _node_label(nodes, idx)
        tokens, compact = _tokenize_bone_name(name)

        if any(_keyword_matches(kw, tokens, compact) for kw in helper_kw):
            roles[idx] = "helper_or_twist_bone"
            continue

        if any(_keyword_matches(kw, tokens, compact) for kw in face_kw):
            roles[idx] = "face_bone"
            continue

        matches_sway = any(_keyword_matches(kw, tokens, compact) for kw in all_sway_kw)
        matches_body = any(_keyword_matches(kw, tokens, compact) for kw in body_kw)

        if matches_body and not matches_sway and idx not in forced_nodes:
            roles[idx] = "body_bone"
            continue

        if "mesh" in node and idx not in skin_joints and not matches_sway and idx not in forced_nodes:
            roles[idx] = "non_bone_node"
            continue

        roles[idx] = "candidate_bone"

    return roles


def _find_nearest_humanoid_anchor(
    node_idx: int,
    parent_map: Mapping[int, int],
    node_to_bone: Mapping[int, str],
) -> tuple[int | None, str | None]:
    curr = parent_map.get(node_idx)
    while curr is not None:
        if curr in node_to_bone:
            return curr, node_to_bone[curr]
        curr = parent_map.get(curr)
    return None, None


def _extract_excluded_non_candidate_chains(
    nodes: Sequence[Mapping[str, Any]],
    parent_map: Mapping[int, int],
    children_map: Mapping[int, list[int]],
    node_to_bone: Mapping[int, str],
    roles: Mapping[int, str],
) -> list[dict[str, Any]]:
    """Group body, face, and helper/twist bones into readable excluded chains."""
    excluded: list[dict[str, Any]] = []
    visited: set[int] = set()

    def _body_region(idx: int) -> str:
        hb = node_to_bone.get(idx)
        if hb is not None:
            return _HUMANOID_BODY_REGIONS.get(hb, "body")
        role = roles[idx]
        if role == "face_bone":
            return "face"
        if role == "helper_or_twist_bone":
            return "helper"
        name_low = _node_label(nodes, idx).lower()
        if any(k in name_low for k in ("arm", "hand", "finger", "shoulder", "elbow", "wrist")):
            return "arm"
        if any(k in name_low for k in ("leg", "thigh", "shin", "calf", "foot", "toe", "knee")):
            return "leg"
        if any(k in name_low for k in ("spine", "chest", "hips", "pelvis", "neck", "head")):
            return "torso"
        return "body"

    def _trace_same_group(start: int, target_role: str, target_region: str) -> list[int]:
        chain = [start]
        visited.add(start)
        curr = start
        while True:
            matching_children = [
                ch
                for ch in children_map.get(curr, [])
                if ch not in visited
                and roles.get(ch) == target_role
                and _body_region(ch) == target_region
            ]
            if len(matching_children) == 1:
                nxt = matching_children[0]
                chain.append(nxt)
                visited.add(nxt)
                curr = nxt
            else:
                break
        return chain

    def _append_excluded_entry(chain: list[int], role: str, reg: str) -> None:
        anchor_node, anchor_bone = _find_nearest_humanoid_anchor(
            chain[0], parent_map, node_to_bone
        )
        if role == "body_bone":
            reason = "body_chain"
            detail = (
                f"Body bone chain (region='{reg}') excluded from automatic SpringBone "
                "generation; body skeleton bones must remain driven by humanoid animation."
            )
        elif role == "face_bone":
            reason = "face_bone"
            detail = (
                "Facial/eye/jaw bone excluded from automatic SpringBone generation."
            )
        else:
            reason = "helper_or_twist_bone"
            detail = (
                "Twist/IK/helper/control bone excluded from automatic SpringBone generation."
            )
        excluded.append(
            {
                "name": _node_label(nodes, chain[0]),
                "nodes": chain,
                "node_names": [_node_label(nodes, ni) for ni in chain],
                "joint_count": len(chain),
                "anchor_node": anchor_node,
                "anchor_humanoid_bone": anchor_bone,
                "exclusion_reason": reason,
                "exclusion_label_ja": _EXCLUSION_LABELS_JA[reason],
                "body_region": reg,
                "reason_detail": detail,
            }
        )

    for pass_num in (0, 1):
        for idx in range(len(nodes)):
            if idx in visited:
                continue
            role = roles[idx]
            if role not in ("body_bone", "face_bone", "helper_or_twist_bone"):
                continue
            reg = _body_region(idx)
            if pass_num == 0:
                parent = parent_map.get(idx)
                if (
                    parent is not None
                    and parent not in visited
                    and roles.get(parent) == role
                    and _body_region(parent) == reg
                ):
                    continue
            chain = _trace_same_group(idx, role, reg)
            _append_excluded_entry(chain, role, reg)

    return excluded


def _max_candidate_depth(
    node_idx: int,
    children_map: Mapping[int, list[int]],
    roles: Mapping[int, str],
) -> int:
    cand_children = [
        ch for ch in children_map.get(node_idx, []) if roles.get(ch) == "candidate_bone"
    ]
    if not cand_children:
        return 1
    return 1 + max(_max_candidate_depth(ch, children_map, roles) for ch in cand_children)


def _decompose_candidate_subtree(
    root_idx: int,
    children_map: Mapping[int, list[int]],
    roles: Mapping[int, str],
    out_chains: list[list[int]],
    out_containers: list[int],
) -> None:
    """Split a candidate bone subtree into disjoint linear parent-child chains."""
    path: list[int] = [root_idx]
    curr = root_idx
    while True:
        cand_children = [
            ch for ch in children_map.get(curr, []) if roles.get(ch) == "candidate_bone"
        ]
        if len(cand_children) == 0:
            out_chains.append(path)
            return
        if len(cand_children) == 1:
            curr = cand_children[0]
            path.append(curr)
            continue

        if len(path) == 1:
            out_containers.append(curr)
            for ch in cand_children:
                _decompose_candidate_subtree(
                    ch, children_map, roles, out_chains, out_containers
                )
            return

        depths = [
            (_max_candidate_depth(ch, children_map, roles), -pos, ch)
            for pos, ch in enumerate(cand_children)
        ]
        depths.sort(reverse=True)
        primary_child = depths[0][2]
        secondary_children = [ch for ch in cand_children if ch != primary_child]

        curr = primary_child
        path.append(curr)
        for sec in secondary_children:
            _decompose_candidate_subtree(
                sec, children_map, roles, out_chains, out_containers
            )


def _extract_candidate_chains(
    nodes: Sequence[Mapping[str, Any]],
    parent_map: Mapping[int, int],
    children_map: Mapping[int, list[int]],
    roles: Mapping[int, str],
) -> tuple[list[list[int]], list[int]]:
    """Return (candidate_chains, branch_container_nodes)."""
    chains: list[list[int]] = []
    containers: list[int] = []
    for idx in range(len(nodes)):
        if roles.get(idx) != "candidate_bone":
            continue
        parent = parent_map.get(idx)
        if parent is not None and roles.get(parent) == "candidate_bone":
            continue
        _decompose_candidate_subtree(idx, children_map, roles, chains, containers)
    return chains, containers


def _classify_chain(
    chain_names: Sequence[str],
    anchor_humanoid_bone: str | None,
    det_cfg: Mapping[str, Any],
) -> tuple[str | None, str | None, list[str]]:
    """Classify a candidate chain into a preset category."""
    cat_order: Sequence[str] = det_cfg["category_order"]
    cat_rules: Mapping[str, Mapping[str, Any]] = det_cfg["category_rules"]

    if anchor_humanoid_bone is not None:
        for cat in cat_order:
            rule = cat_rules[cat]
            if anchor_humanoid_bone not in rule["anchor_humanoid_bones"]:
                continue
            matched = _find_matching_keywords(rule["name_keywords"], chain_names)
            if matched:
                return cat, "keyword_and_anchor", matched

    for cat in cat_order:
        rule = cat_rules[cat]
        if not rule["allow_keyword_without_anchor"]:
            continue
        matched = _find_matching_keywords(rule["name_keywords"], chain_names)
        if matched:
            return cat, "keyword_only", matched

    if anchor_humanoid_bone is not None:
        for cat in cat_order:
            rule = cat_rules[cat]
            if (
                rule["allow_anchor_only_fallback"]
                and anchor_humanoid_bone in rule["anchor_humanoid_bones"]
            ):
                return cat, "anchor_fallback", []

    return None, None, []


def _select_length_tier(
    chain_length_m: float,
    joint_count: int,
    length_tiers: Mapping[str, Mapping[str, Any]],
) -> tuple[str, str]:
    """Choose ('short'|'medium'|'long', method) from physical length or joint count."""
    if chain_length_m > _LENGTH_EPS:
        if chain_length_m <= float(length_tiers["short"]["max_length_m"]):
            return "short", "physical_length_m"
        if chain_length_m <= float(length_tiers["medium"]["max_length_m"]):
            return "medium", "physical_length_m"
        return "long", "physical_length_m"

    if joint_count <= int(length_tiers["short"]["max_joints_fallback"]):
        return "short", "joint_count_fallback"
    if joint_count <= int(length_tiers["medium"]["max_joints_fallback"]):
        return "medium", "joint_count_fallback"
    return "long", "joint_count_fallback"


def _build_spring_joints(
    chain_nodes: Sequence[int],
    preset: Mapping[str, Any],
    tier_cfg: Mapping[str, Any],
    bounds: Mapping[str, Sequence[float]],
) -> list[dict[str, Any]]:
    """Compute per-joint VRM 1.0 VRMC_springBone joint objects along a chain."""
    n = len(chain_nodes)
    profile = preset["joint_profile"]

    base_stiffness = float(preset["stiffness"]) * float(tier_cfg["stiffness_scale"])
    base_gravity = float(preset["gravityPower"]) * float(tier_cfg["gravity_scale"])
    base_drag = float(preset["dragForce"]) * float(tier_cfg["drag_scale"])
    base_radius = float(preset["hitRadius"]) * float(tier_cfg["hit_radius_scale"])
    gravity_dir = [float(v) for v in preset["gravityDir"]]

    joints: list[dict[str, Any]] = []
    denom = float(max(n - 1, 1))
    for i, node_idx in enumerate(chain_nodes):
        t = float(i) / denom
        stiffness = _round_float(
            _clamp(
                base_stiffness * _lerp(1.0, float(profile["stiffness_tip_ratio"]), t),
                bounds["stiffness"],
            )
        )
        gravity_power = _round_float(
            _clamp(
                base_gravity * _lerp(1.0, float(profile["gravity_tip_ratio"]), t),
                bounds["gravityPower"],
            )
        )
        drag_force = _round_float(
            _clamp(
                base_drag * _lerp(1.0, float(profile["drag_tip_ratio"]), t),
                bounds["dragForce"],
            )
        )
        hit_radius = _round_float(
            _clamp(
                base_radius * _lerp(1.0, float(profile["hit_radius_tip_ratio"]), t),
                bounds["hitRadius"],
            )
        )
        joints.append(
            {
                "node": int(node_idx),
                "hitRadius": hit_radius,
                "stiffness": stiffness,
                "gravityPower": gravity_power,
                "gravityDir": list(gravity_dir),
                "dragForce": drag_force,
            }
        )
    return joints


def _ensure_extension_used(gltf: dict[str, Any], ext_name: str) -> None:
    used = gltf.get("extensionsUsed")
    if not isinstance(used, list):
        gltf["extensionsUsed"] = [ext_name]
    elif ext_name not in used:
        used.append(ext_name)


# ---------------------------------------------------------------------------
# Public orchestration API, text formatter, file runner, and CLI
# ---------------------------------------------------------------------------


def generate_springbones(
    gltf: Mapping[str, Any],
    *,
    presets: Mapping[str, Any] | None = None,
    presets_path: str | Path | None = None,
    categories: Sequence[str] | None = None,
    link_existing_collider_groups: bool | None = None,
    overrides: Mapping[str, Any] | str | Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Auto-generate VRM 1.0 VRMC_springBone springs from a glTF JSON dict.

    Non-destructive: returns ``(new_gltf_dict, report_dict)`` without mutating
    ``gltf``, ``presets``, or ``overrides``, and preserves all existing
    springs, colliders, and colliderGroups.
    """
    if presets is not None and presets_path is not None:
        raise SpringBoneConfigError(
            "Specify either 'presets' or 'presets_path', not both."
        )

    if presets is not None:
        cfg = validate_springbone_presets(presets)
        presets_source = "<in-memory>"
    else:
        resolved_path = (
            Path(presets_path) if presets_path is not None else DEFAULT_PRESETS_PATH
        )
        cfg = load_springbone_presets(resolved_path)
        presets_source = str(resolved_path)

    overrides_record: dict[str, Any] | None = None
    chain_overrides_map: dict[str, str] = {}
    forced_candidate_root_names: frozenset[str] = frozenset()
    if overrides is not None:
        cfg, overrides_record = himorogi_overrides.apply_springbone_overrides(
            cfg, overrides
        )
        cfg = validate_springbone_presets(cfg)
        chain_overrides_map = {
            entry["bone_name"]: entry["target"]
            for entry in overrides_record["springbone"]["chain_overrides"]
        }
        forced_candidate_root_names = frozenset(
            bn
            for bn, tgt in chain_overrides_map.items()
            if tgt != himorogi_overrides.CHAIN_OVERRIDE_EXCLUDE
        )

    enabled_categories: set[str] | None = None
    if categories is not None:
        valid_cats = set(cfg["detection"]["category_order"])
        enabled_categories = set()
        for c in categories:
            if not isinstance(c, str) or c not in valid_cats:
                raise SpringBoneConfigError(
                    f"Unknown category {c!r}. Valid categories: {sorted(valid_cats)}."
                )
            enabled_categories.add(c)

    nodes, parent_map, children_map = _validate_gltf_input(gltf)
    world_positions = _compute_world_positions(nodes, parent_map)

    bone_to_node, node_to_bone, humanoid_source = _resolve_humanoid_bones(gltf, nodes)
    existing_info = _inspect_existing_springbone(
        gltf, nodes, children_map, node_to_bone
    )

    det_cfg = cfg["detection"]
    should_link_cg = (
        bool(link_existing_collider_groups)
        if link_existing_collider_groups is not None
        else bool(det_cfg["link_existing_collider_groups"])
    )

    roles = _classify_nodes(
        gltf,
        nodes,
        children_map,
        node_to_bone,
        det_cfg,
        forced_candidate_root_names=forced_candidate_root_names,
    )
    excluded_chains = _extract_excluded_non_candidate_chains(
        nodes, parent_map, children_map, node_to_bone, roles
    )

    candidate_chains, branch_containers = _extract_candidate_chains(
        nodes, parent_map, children_map, roles
    )

    for c_node in branch_containers:
        anchor_node, anchor_bone = _find_nearest_humanoid_anchor(
            c_node, parent_map, node_to_bone
        )
        excluded_chains.append(
            {
                "name": _node_label(nodes, c_node),
                "nodes": [c_node],
                "node_names": [_node_label(nodes, c_node)],
                "joint_count": 1,
                "anchor_node": anchor_node,
                "anchor_humanoid_bone": anchor_bone,
                "exclusion_reason": "branch_container_node",
                "exclusion_label_ja": _EXCLUSION_LABELS_JA["branch_container_node"],
                "reason_detail": (
                    "Container/group node branching into multiple independent sway strands "
                    "excluded as a joint so child strands do not share a conflicting root."
                ),
            }
        )

    min_joints = int(det_cfg["min_chain_joints"])
    max_joints = int(det_cfg["max_chain_joints"])
    covered_nodes: dict[int, list[str]] = existing_info["covered_nodes"]
    region_to_cg: dict[str, list[int]] = existing_info["region_to_cg_indices"]

    new_springs: list[dict[str, Any]] = []
    generated_reports: list[dict[str, Any]] = []
    generated_by_category: dict[str, int] = {}
    warnings: list[str] = []
    chain_override_events: dict[str, list[dict[str, Any]]] = {}

    base_spring_index = int(existing_info["existing_spring_count_v1"])

    for chain in candidate_chains:
        chain_names = [_node_label(nodes, ni) for ni in chain]
        root_name = chain_names[0]
        override_target = chain_overrides_map.get(root_name)
        anchor_node, anchor_bone = _find_nearest_humanoid_anchor(
            chain[0], parent_map, node_to_bone
        )
        anchor_name = _node_label(nodes, anchor_node) if anchor_node is not None else None

        overlapping = {
            ni: covered_nodes[ni] for ni in chain if ni in covered_nodes
        }
        if overlapping:
            refs = sorted({r for rlist in overlapping.values() for r in rlist})
            excluded_chains.append(
                {
                    "name": chain_names[0],
                    "nodes": list(chain),
                    "node_names": chain_names,
                    "joint_count": len(chain),
                    "anchor_node": anchor_node,
                    "anchor_humanoid_bone": anchor_bone,
                    "exclusion_reason": "existing_spring_overlap",
                    "exclusion_label_ja": _EXCLUSION_LABELS_JA["existing_spring_overlap"],
                    "overlapping_nodes": sorted(overlapping.keys()),
                    "existing_spring_refs": refs,
                    "reason_detail": (
                        f"Chain overlaps with existing SpringBone ({', '.join(refs)}); "
                        "existing springs are preserved without overwriting."
                    ),
                }
            )
            if override_target is not None:
                chain_override_events.setdefault(root_name, []).append(
                    {
                        "bone_name": root_name,
                        "target": override_target,
                        "status": "skipped",
                        "status_label_ja": himorogi_overrides.CHAIN_OVERRIDE_STATUS_LABELS_JA["skipped"],
                        "matched": True,
                        "bone_exists_in_model": True,
                        "previous_category": None,
                        "applied_category": None,
                        "nodes": list(chain),
                        "spring_name": None,
                        "reason": (
                            f"Chain root '{root_name}' overlaps existing SpringBone "
                            f"({', '.join(refs)}); existing spring preserved."
                        ),
                    }
                )
            continue

        if len(chain) < min_joints:
            excluded_chains.append(
                {
                    "name": chain_names[0],
                    "nodes": list(chain),
                    "node_names": chain_names,
                    "joint_count": len(chain),
                    "anchor_node": anchor_node,
                    "anchor_humanoid_bone": anchor_bone,
                    "exclusion_reason": "chain_too_short",
                    "exclusion_label_ja": _EXCLUSION_LABELS_JA["chain_too_short"],
                    "reason_detail": (
                        f"Chain has {len(chain)} joint(s), fewer than required "
                        f"min_chain_joints={min_joints} for a VRM 1.0 spring chain."
                    ),
                }
            )
            if override_target is not None:
                chain_override_events.setdefault(root_name, []).append(
                    {
                        "bone_name": root_name,
                        "target": override_target,
                        "status": "skipped",
                        "status_label_ja": himorogi_overrides.CHAIN_OVERRIDE_STATUS_LABELS_JA["skipped"],
                        "matched": True,
                        "bone_exists_in_model": True,
                        "previous_category": None,
                        "applied_category": None,
                        "nodes": list(chain),
                        "spring_name": None,
                        "reason": (
                            f"Chain root '{root_name}' has {len(chain)} joint(s), "
                            f"fewer than min_chain_joints={min_joints}."
                        ),
                    }
                )
            continue

        if len(chain) > max_joints:
            excluded_chains.append(
                {
                    "name": chain_names[0],
                    "nodes": list(chain),
                    "node_names": chain_names,
                    "joint_count": len(chain),
                    "anchor_node": anchor_node,
                    "anchor_humanoid_bone": anchor_bone,
                    "exclusion_reason": "chain_too_long",
                    "exclusion_label_ja": _EXCLUSION_LABELS_JA["chain_too_long"],
                    "reason_detail": (
                        f"Chain has {len(chain)} joint(s), exceeding configured "
                        f"max_chain_joints={max_joints}."
                    ),
                }
            )
            if override_target is not None:
                chain_override_events.setdefault(root_name, []).append(
                    {
                        "bone_name": root_name,
                        "target": override_target,
                        "status": "skipped",
                        "status_label_ja": himorogi_overrides.CHAIN_OVERRIDE_STATUS_LABELS_JA["skipped"],
                        "matched": True,
                        "bone_exists_in_model": True,
                        "previous_category": None,
                        "applied_category": None,
                        "nodes": list(chain),
                        "spring_name": None,
                        "reason": (
                            f"Chain root '{root_name}' has {len(chain)} joint(s), "
                            f"exceeding max_chain_joints={max_joints}."
                        ),
                    }
                )
            continue

        auto_category, auto_method, auto_kw = _classify_chain(
            chain_names, anchor_bone, det_cfg
        )

        if override_target == himorogi_overrides.CHAIN_OVERRIDE_EXCLUDE:
            excluded_chains.append(
                {
                    "name": chain_names[0],
                    "nodes": list(chain),
                    "node_names": chain_names,
                    "joint_count": len(chain),
                    "anchor_node": anchor_node,
                    "anchor_humanoid_bone": anchor_bone,
                    "previous_category": auto_category,
                    "exclusion_reason": "override_excluded",
                    "exclusion_label_ja": _EXCLUSION_LABELS_JA["override_excluded"],
                    "reason_detail": (
                        f"Chain root '{root_name}' explicitly excluded by user "
                        "overrides (springbone.chain_overrides='exclude')."
                    ),
                }
            )
            chain_override_events.setdefault(root_name, []).append(
                {
                    "bone_name": root_name,
                    "target": override_target,
                    "status": "excluded",
                    "status_label_ja": himorogi_overrides.CHAIN_OVERRIDE_STATUS_LABELS_JA["excluded"],
                    "matched": True,
                    "bone_exists_in_model": True,
                    "previous_category": auto_category,
                    "applied_category": None,
                    "nodes": list(chain),
                    "spring_name": None,
                    "reason": (
                        f"Chain root '{root_name}' excluded from SpringBone "
                        "generation by chain_overrides ('exclude')."
                    ),
                }
            )
            continue

        if override_target is not None:
            category = override_target
            match_method = "chain_override"
            matched_kw: list[str] = []
        else:
            category, match_method, matched_kw = auto_category, auto_method, auto_kw

        if category is None or match_method is None:
            excluded_chains.append(
                {
                    "name": chain_names[0],
                    "nodes": list(chain),
                    "node_names": chain_names,
                    "joint_count": len(chain),
                    "anchor_node": anchor_node,
                    "anchor_humanoid_bone": anchor_bone,
                    "exclusion_reason": "unclassified_chain",
                    "exclusion_label_ja": _EXCLUSION_LABELS_JA["unclassified_chain"],
                    "reason_detail": (
                        f"Chain anchored to {anchor_bone or 'unmapped ancestor'} did not "
                        "match any configured category keyword or anchor fallback rule."
                    ),
                }
            )
            continue

        if enabled_categories is not None and category not in enabled_categories:
            excluded_chains.append(
                {
                    "name": chain_names[0],
                    "nodes": list(chain),
                    "node_names": chain_names,
                    "joint_count": len(chain),
                    "anchor_node": anchor_node,
                    "anchor_humanoid_bone": anchor_bone,
                    "detected_category": category,
                    "exclusion_reason": "category_filtered_out",
                    "exclusion_label_ja": _EXCLUSION_LABELS_JA["category_filtered_out"],
                    "reason_detail": (
                        f"Matched category '{category}' was excluded by caller category filter."
                    ),
                }
            )
            if override_target is not None:
                chain_override_events.setdefault(root_name, []).append(
                    {
                        "bone_name": root_name,
                        "target": override_target,
                        "status": "skipped",
                        "status_label_ja": himorogi_overrides.CHAIN_OVERRIDE_STATUS_LABELS_JA["skipped"],
                        "matched": True,
                        "bone_exists_in_model": True,
                        "previous_category": auto_category,
                        "applied_category": None,
                        "nodes": list(chain),
                        "spring_name": None,
                        "reason": (
                            f"Override category '{category}' for '{root_name}' was "
                            "excluded by caller category filter."
                        ),
                    }
                )
            continue

        seg_lengths = [
            _vec3_dist(world_positions[chain[i]], world_positions[chain[i + 1]])
            for i in range(len(chain) - 1)
        ]
        chain_length_m = _round_float(sum(seg_lengths))
        tier_name, tier_method = _select_length_tier(
            chain_length_m, len(chain), cfg["length_tiers"]
        )
        preset = cfg["presets"][category]
        tier_cfg = cfg["length_tiers"][tier_name]

        joints_generated = _build_spring_joints(
            chain, preset, tier_cfg, cfg["bounds"]
        )

        spring_name = f"{category}:{chain_names[0]}"
        spring_obj: dict[str, Any] = {
            "name": spring_name,
            "joints": joints_generated,
        }

        linked_cgs: list[int] = []
        if should_link_cg:
            seen_cg: set[int] = set()
            for reg in preset["collider_group_regions"]:
                for cg_idx in region_to_cg.get(reg, []):
                    if cg_idx not in seen_cg:
                        seen_cg.add(cg_idx)
                        linked_cgs.append(cg_idx)
            if linked_cgs:
                spring_obj["colliderGroups"] = list(linked_cgs)

        spring_idx = base_spring_index + len(new_springs)
        new_springs.append(spring_obj)
        generated_by_category[category] = generated_by_category.get(category, 0) + 1

        rationale = (
            f"Classified as '{category}' via {match_method}"
            + (f" (keywords={matched_kw})" if matched_kw else "")
            + (f" under humanoid '{anchor_bone}'" if anchor_bone else "")
            + f"; chain has {len(chain)} joints, length={chain_length_m}m -> "
            f"tier='{tier_name}' ({tier_method}). "
            f"Preset base(stiffness={preset['stiffness']}, gravityPower={preset['gravityPower']}, "
            f"dragForce={preset['dragForce']}, hitRadius={preset['hitRadius']}) scaled by "
            f"tier(stiffness*{tier_cfg['stiffness_scale']}, gravity*{tier_cfg['gravity_scale']}, "
            f"drag*{tier_cfg['drag_scale']}, radius*{tier_cfg['hit_radius_scale']}) "
            f"with root-to-tip taper profile."
        )

        generated_reports.append(
            {
                "spring_index": spring_idx,
                "name": spring_name,
                "category": category,
                "anchor_node": anchor_node,
                "anchor_node_name": anchor_name,
                "anchor_humanoid_bone": anchor_bone,
                "nodes": list(chain),
                "node_names": chain_names,
                "joint_count": len(chain),
                "chain_length_m": chain_length_m,
                "segment_lengths_m": [_round_float(x) for x in seg_lengths],
                "length_tier": tier_name,
                "length_tier_method": tier_method,
                "match_method": match_method,
                "matched_keywords": matched_kw,
                "linked_collider_groups": linked_cgs,
                "preset_used": copy.deepcopy(dict(preset)),
                "length_tier_used": copy.deepcopy(dict(tier_cfg)),
                "joints_generated": copy.deepcopy(joints_generated),
                "rationale": rationale,
            }
        )

        if override_target is not None:
            chain_override_events.setdefault(root_name, []).append(
                {
                    "bone_name": root_name,
                    "target": override_target,
                    "status": "applied",
                    "status_label_ja": himorogi_overrides.CHAIN_OVERRIDE_STATUS_LABELS_JA["applied"],
                    "matched": True,
                    "bone_exists_in_model": True,
                    "previous_category": auto_category,
                    "applied_category": category,
                    "nodes": list(chain),
                    "spring_name": spring_name,
                    "reason": (
                        f"Chain root '{root_name}' classified as '{category}' via chain_overrides"
                        + (
                            f" (overriding '{auto_category}')."
                            if auto_category is not None
                            else " (previously unclassified)."
                        )
                    ),
                }
            )

    if overrides_record is not None:
        node_roles_by_name: dict[str, list[str]] = {}
        for ni in range(len(nodes)):
            node_roles_by_name.setdefault(_node_label(nodes, ni), []).append(
                roles.get(ni, "unknown")
            )
        final_chain_records: list[dict[str, Any]] = []
        for bone_name, target in chain_overrides_map.items():
            if bone_name in chain_override_events:
                final_chain_records.extend(chain_override_events[bone_name])
            else:
                exists = bone_name in node_roles_by_name
                if exists:
                    found_roles = sorted(set(node_roles_by_name[bone_name]))
                    no_match_reason = (
                        f"Bone '{bone_name}' exists in model (role={found_roles}) "
                        "but is not an eligible candidate chain root; no match."
                    )
                else:
                    no_match_reason = (
                        f"Bone '{bone_name}' not found in model; no match."
                    )
                final_chain_records.append(
                    {
                        "bone_name": bone_name,
                        "target": target,
                        "status": "no_match",
                        "status_label_ja": himorogi_overrides.CHAIN_OVERRIDE_STATUS_LABELS_JA["no_match"],
                        "matched": False,
                        "bone_exists_in_model": exists,
                        "previous_category": None,
                        "applied_category": None,
                        "nodes": [],
                        "spring_name": None,
                        "reason": no_match_reason,
                    }
                )
        overrides_record["springbone"]["chain_overrides"] = final_chain_records
        overrides_summary = overrides_record["summary"]
        overrides_summary["chain_overrides_total"] = len(final_chain_records)
        overrides_summary["chain_overrides_applied"] = sum(
            1 for r in final_chain_records if r["status"] == "applied"
        )
        overrides_summary["chain_overrides_excluded"] = sum(
            1 for r in final_chain_records if r["status"] == "excluded"
        )
        overrides_summary["chain_overrides_no_match"] = sum(
            1 for r in final_chain_records if r["status"] == "no_match"
        )
        overrides_summary["chain_overrides_skipped"] = sum(
            1 for r in final_chain_records if r["status"] == "skipped"
        )
        for u_sec in overrides_record["unsupported_sections"]:
            warnings.append(str(u_sec["reason"]))
        for cl in overrides_record["springbone"]["clamped_parameters"]:
            warnings.append(
                f"Override 'springbone.presets.{cl['category']}.{cl['parameter']}'="
                f"{cl['requested']} was clamped to {cl['after']} "
                f"(bounds={cl['bounds']})."
            )

    result: dict[str, Any] = copy.deepcopy(dict(gltf))
    if new_springs:
        if not isinstance(result.get("extensions"), dict):
            result["extensions"] = {}
        ext_dict = result["extensions"]
        if not isinstance(ext_dict.get(SPRING_BONE_EXTENSION_NAME), dict):
            ext_dict[SPRING_BONE_EXTENSION_NAME] = {"specVersion": VRM_SPEC_VERSION}
        sb_dict = ext_dict[SPRING_BONE_EXTENSION_NAME]
        if "specVersion" not in sb_dict:
            sb_dict["specVersion"] = VRM_SPEC_VERSION
        if not isinstance(sb_dict.get("springs"), list):
            sb_dict["springs"] = []
        sb_dict["springs"].extend(copy.deepcopy(new_springs))
        _ensure_extension_used(result, SPRING_BONE_EXTENSION_NAME)

    if not new_springs and not existing_info["preserved_springs"]:
        warnings.append(
            "No eligible secondary sway chains detected; no VRMC_springBone springs generated."
        )
    if new_springs and existing_info["existing_collider_count"] == 0:
        warnings.append(
            "Generated SpringBone springs have 0 colliders present in input glTF; "
            "run convert_annotate.py or author colliders to prevent clipping."
        )

    excluded_by_reason: dict[str, int] = {}
    for ex in excluded_chains:
        r = str(ex["exclusion_reason"])
        excluded_by_reason[r] = excluded_by_reason.get(r, 0) + 1

    total_joints_generated = sum(item["joint_count"] for item in generated_reports)

    report: dict[str, Any] = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "presets_source": presets_source,
        "presets_schema_version": int(cfg["schema_version"]),
        "config_used": copy.deepcopy(cfg),
        "humanoid_resolution": {
            "source": humanoid_source,
            "resolved_bone_count": len(bone_to_node),
            "bones": dict(sorted(bone_to_node.items())),
        },
        "generated_springs": generated_reports,
        "preserved_existing_springs": existing_info["preserved_springs"],
        "preserved_colliders": {
            "collider_count": int(existing_info["existing_collider_count"]),
            "collider_group_count": int(existing_info["existing_collider_group_count"]),
            "modified": False,
        },
        "excluded_chains": excluded_chains,
        "warnings": warnings,
        "summary": {
            "total_nodes": len(nodes),
            "springs_existing_before": int(existing_info["existing_spring_count_v1"]),
            "springs_generated": len(generated_reports),
            "springs_total_after": int(existing_info["existing_spring_count_v1"]) + len(generated_reports),
            "joints_generated": total_joints_generated,
            "generated_by_category": dict(sorted(generated_by_category.items())),
            "preserved_existing_entries": len(existing_info["preserved_springs"]),
            "excluded_chains_count": len(excluded_chains),
            "excluded_by_reason": dict(sorted(excluded_by_reason.items())),
            "colliders_preserved": int(existing_info["existing_collider_count"]),
            "collider_groups_preserved": int(existing_info["existing_collider_group_count"]),
        },
    }

    if overrides_record is not None:
        report["overrides_applied"] = overrides_record

    return result, report


def format_springbone_report_text(report: Mapping[str, Any]) -> str:
    """Render a human-readable text summary of a SpringBone generation report."""
    s = report["summary"]
    lines: list[str] = [
        "=== VRM SpringBone Auto-Attach Report ===",
        f"Presets source : {report.get('presets_source', '<unknown>')}",
        f"Humanoid source: {report['humanoid_resolution']['source']} "
        f"({report['humanoid_resolution']['resolved_bone_count']} bones)",
        f"Springs        : generated={s['springs_generated']}, "
        f"existing_before={s['springs_existing_before']}, "
        f"total_after={s['springs_total_after']} "
        f"(joints_generated={s['joints_generated']})",
        f"Colliders      : preserved={s['colliders_preserved']} "
        f"(groups={s['collider_groups_preserved']}, modified=False)",
        f"Excluded chains: {s['excluded_chains_count']} ({s['excluded_by_reason']})",
        "",
    ]

    if report["generated_springs"]:
        lines.append("[Generated Springs]")
        for item in report["generated_springs"]:
            j0 = item["joints_generated"][0]
            jt = item["joints_generated"][-1]
            lines.append(
                f"  - #{item['spring_index']} {item['name']} "
                f"[cat={item['category']}, tier={item['length_tier']}, "
                f"joints={item['joint_count']}, len={item['chain_length_m']}m, "
                f"match={item['match_method']}]"
            )
            lines.append(
                f"    nodes={item['node_names']} | "
                f"root(stiff={j0['stiffness']}, grav={j0['gravityPower']}, "
                f"drag={j0['dragForce']}, r={j0['hitRadius']}) -> "
                f"tip(stiff={jt['stiffness']}, grav={jt['gravityPower']}, "
                f"drag={jt['dragForce']}, r={jt['hitRadius']})"
            )
            lines.append(f"    rationale: {item['rationale']}")
        lines.append("")

    if report["preserved_existing_springs"]:
        lines.append("[Preserved Existing Springs]")
        for item in report["preserved_existing_springs"]:
            lines.append(
                f"  - {item['source']}[{item['spring_index']}] {item['name']} "
                f"({item['status_label_ja']}): nodes={item['node_names']}"
            )
        lines.append("")

    if report["excluded_chains"]:
        lines.append("[Excluded Chains]")
        for item in report["excluded_chains"]:
            lines.append(
                f"  - {item['name']} [{item['exclusion_reason']} / {item['exclusion_label_ja']}]: "
                f"nodes={item['node_names']} — {item['reason_detail']}"
            )
        lines.append("")

    if "overrides_applied" in report:
        ovr = report["overrides_applied"]
        sb_ovr = ovr.get("springbone", {})
        lines.append("[Overrides Applied]")
        lines.append(
            f"  source={ovr.get('source', '<unknown>')} "
            f"(schema_version={ovr.get('schema_version')})"
        )
        for cat, kw_diff in sb_ovr.get("keywords", {}).items():
            lines.append(
                f"  - keywords[{cat}]: added={kw_diff.get('added', [])}, "
                f"removed={kw_diff.get('removed', [])}"
            )
        for co in sb_ovr.get("chain_overrides", []):
            lines.append(
                f"  - chain_override[{co['bone_name']} -> {co['target']}]: "
                f"status={co['status']} ({co.get('status_label_ja', '')}) — {co['reason']}"
            )
        for cat, p_rec in sb_ovr.get("presets", {}).items():
            for pkey, pinfo in p_rec.items():
                if isinstance(pinfo, Mapping) and "before" in pinfo and "after" in pinfo:
                    clamp_tag = " [CLAMPED]" if pinfo.get("clamped") else ""
                    lines.append(
                        f"  - preset[{cat}.{pkey}]: {pinfo['before']} -> {pinfo['after']}"
                        f" (requested={pinfo.get('requested')}){clamp_tag}"
                    )
                elif isinstance(pinfo, Mapping):
                    for skey, sinfo in pinfo.items():
                        lines.append(
                            f"  - preset[{cat}.{pkey}.{skey}]: "
                            f"{sinfo['before']} -> {sinfo['after']}"
                        )
        for u_sec in ovr.get("unsupported_sections", []):
            lines.append(
                f"  - unsupported_section[{u_sec['section']}]: {u_sec['reason']}"
            )
        lines.append("")

    if report.get("warnings"):
        lines.append("[Warnings]")
        for w in report["warnings"]:
            lines.append(f"  ! {w}")
        lines.append("")

    return "\n".join(lines)


def generate_springbones_file(
    input_path: str | Path,
    output_path: str | Path,
    *,
    report_path: str | Path | None = None,
    text_report_path: str | Path | None = None,
    presets_path: str | Path | None = None,
    categories: Sequence[str] | None = None,
    link_existing_collider_groups: bool | None = None,
    overrides: Mapping[str, Any] | str | Path | None = None,
    indent: int = 2,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Read a glTF JSON file, generate SpringBone springs, and write outputs.

    Guarantees:
    - Never overwrites the input file, preset configuration file, or overrides file.
    - Performs all validation and generation before creating any output files;
      on any error, raises ``SpringBoneError`` or ``OverrideError`` and writes nothing.
    """
    in_p = Path(input_path)
    out_p = Path(output_path)
    cfg_p = Path(presets_path) if presets_path is not None else DEFAULT_PRESETS_PATH
    rep_p = Path(report_path) if report_path is not None else None
    txt_p = Path(text_report_path) if text_report_path is not None else None
    ovr_p = Path(overrides) if isinstance(overrides, (str, Path)) else None

    if _same_path(out_p, in_p) or _same_path(out_p, cfg_p) or (
        ovr_p is not None and _same_path(out_p, ovr_p)
    ):
        raise SpringBoneInputError(
            f"Output path '{out_p}' must not overwrite input file '{in_p}', presets '{cfg_p}', or overrides."
        )
    if rep_p is not None and (
        _same_path(rep_p, in_p)
        or _same_path(rep_p, cfg_p)
        or _same_path(rep_p, out_p)
        or (ovr_p is not None and _same_path(rep_p, ovr_p))
    ):
        raise SpringBoneInputError(
            f"Report path '{rep_p}' must be distinct from input, output, presets, and overrides paths."
        )
    if txt_p is not None and (
        _same_path(txt_p, in_p)
        or _same_path(txt_p, cfg_p)
        or _same_path(txt_p, out_p)
        or (rep_p is not None and _same_path(txt_p, rep_p))
        or (ovr_p is not None and _same_path(txt_p, ovr_p))
    ):
        raise SpringBoneInputError(
            f"Text report path '{txt_p}' must be distinct from input, output, report, presets, and overrides paths."
        )

    try:
        raw_text = in_p.read_text(encoding="utf-8")
    except OSError as exc:
        raise SpringBoneInputError(f"Failed to read input file '{in_p}': {exc}") from exc

    try:
        gltf_data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise SpringBoneInputError(f"Invalid JSON in input file '{in_p}': {exc}") from exc

    converted, report = generate_springbones(
        gltf_data,
        presets_path=cfg_p,
        categories=categories,
        link_existing_collider_groups=link_existing_collider_groups,
        overrides=overrides,
    )

    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_text(
        json.dumps(converted, indent=indent, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    if rep_p is not None:
        rep_p.parent.mkdir(parents=True, exist_ok=True)
        rep_p.write_text(
            json.dumps(report, indent=indent, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    if txt_p is not None:
        txt_p.parent.mkdir(parents=True, exist_ok=True)
        txt_p.write_text(format_springbone_report_text(report), encoding="utf-8")

    return converted, report


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="convert_springbone.py",
        description=(
            "Auto-generate VRM 1.0 VRMC_springBone springs with initial joint "
            "parameters from external JSON presets without modifying existing "
            "springs or colliders."
        ),
    )
    parser.add_argument("input", help="Input glTF 2.0 JSON file path.")
    parser.add_argument(
        "-o",
        "--output",
        default=None,
        help="Output glTF JSON path (default: <stem>.springbone.json).",
    )
    parser.add_argument(
        "-r",
        "--report",
        default=None,
        help="Output rationale report JSON path (default: <stem>.springbone_report.json).",
    )
    parser.add_argument(
        "--text-report",
        default=None,
        help="Optional path to write a human-readable text rationale summary.",
    )
    parser.add_argument(
        "--presets",
        "--config",
        dest="presets",
        default=None,
        help=f"External SpringBone presets JSON path (default: {DEFAULT_PRESETS_PATH}).",
    )
    parser.add_argument(
        "--categories",
        default=None,
        help="Optional comma-separated whitelist of preset categories (e.g. hair,skirt).",
    )
    parser.add_argument(
        "--overrides",
        default=None,
        help="Optional user overrides JSON file path (schema_version 1).",
    )
    parser.add_argument(
        "--no-link-colliders",
        action="store_true",
        help="Do not link existing VRMC_springBone colliderGroups on generated springs.",
    )
    parser.add_argument(
        "--indent",
        type=int,
        default=2,
        help="JSON output indentation spaces (default: 2).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point. Returns 0 on success, 1 on error."""
    parser = _build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    in_path = Path(args.input)
    out_path = (
        Path(args.output)
        if args.output is not None
        else in_path.with_name(f"{in_path.stem}.springbone.json")
    )
    rep_path = (
        Path(args.report)
        if args.report is not None
        else in_path.with_name(f"{in_path.stem}.springbone_report.json")
    )

    cats: list[str] | None = None
    if args.categories is not None:
        cats = [c.strip() for c in args.categories.split(",") if c.strip()]
        if not cats:
            print("Error: --categories must specify at least one category name.", file=sys.stderr)
            return 1

    try:
        _, report = generate_springbones_file(
            input_path=in_path,
            output_path=out_path,
            report_path=rep_path,
            text_report_path=args.text_report,
            presets_path=args.presets,
            categories=cats,
            link_existing_collider_groups=False if args.no_link_colliders else None,
            overrides=args.overrides,
            indent=args.indent,
        )
    except (SpringBoneError, himorogi_overrides.OverrideError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    s = report["summary"]
    print(
        "SpringBone auto-attach complete: "
        f"generated={s['springs_generated']} (joints={s['joints_generated']}), "
        f"existing={s['springs_existing_before']}, "
        f"excluded_chains={s['excluded_chains_count']}, "
        f"colliders_preserved={s['colliders_preserved']}. "
        f"Output: {out_path} | Report: {rep_path}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
