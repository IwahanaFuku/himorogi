"""Automatic VRM 1.0 skirt cloth collider generator (leg-interference aware).

Adjacent module to ``convert_annotate.py``, ``convert_springbone.py``,
``convert_version.py``, and ``vrm_lint.py`` (without modifying any existing
module or its public API).

Takes a glTF 2.0 JSON dictionary (optionally containing embedded base64 vertex
positions and skinning weights, as well as pre-existing ``VRMC_springBone``
body/leg colliders) and returns a NEW glTF JSON dictionary together with a
structured generation-basis report:

1. Detects skirt cloth bone chains anchored under the humanoid ``hips`` bone
   and classifies each candidate chain into ``confirmed_skirt`` ("スカート確定"),
   ``needs_confirmation`` ("要確認"), or ``excluded`` ("対象外"). Ambiguous
   chains (e.g., unlabeled downward chains under hips, generic cloth/coat
   names, conflicting skirt + non-skirt keywords, single-joint skirt bones, or
   borderline/non-downward geometry) are NEVER auto-fitted and are preserved in
   the report under ``chains.needs_confirmation``.
2. Estimates the skirt's vertical span and radial envelope from skirt-weighted
   mesh vertices (with bone-chain fallback when vertices are unavailable) and
   generates additional ``VRMC_springBone.colliders`` premised on leg-collider
   interference:
   - Pelvic hip-bridge sphere on ``hips`` filling the thigh gap inside the
     skirt waist.
   - Upper-leg skirt-interference capsules on ``leftUpperLeg`` /
     ``rightUpperLeg`` covering the skirt-overlapping thigh zone with expanded
     clearance over base/existing leg colliders while respecting the inner
     skirt vertex envelope.
   - Lower-leg skirt-interference capsules on ``leftLowerLeg`` /
     ``rightLowerLeg`` only when the skirt hem overlaps the shin segment
     (midi/long skirts).
   - Fallback inner-core collider on ``hips`` when confirmed skirt chains exist
     but leg humanoid bones are absent.

Design guarantees:
- Pure Python standard library only, no network access.
- All detection thresholds, keyword lists, percentiles, interference margins,
  overlap ratios, and clamp bounds live in an external JSON file (default:
  ``rules/skirt_collider_thresholds.json``), and applied values are echoed in
  the returned report.
- Non-destructive: never mutates the input glTF dict or config dict, never
  overwrites existing ``VRMC_springBone`` colliders / colliderGroups / springs
  or VRM 0.x ``secondaryAnimation`` entries, and never overwrites input files.
- Out of scope: binary VRM (.vrm) container I/O, cloth simulation, and Unity
  real-device penetration checks.
"""

from __future__ import annotations

import argparse
import base64
import copy
import json
import math
import re
import struct
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

REPORT_SCHEMA_VERSION = 1
CONFIG_SCHEMA_VERSIONS = frozenset({1})
DEFAULT_CONFIG_PATH = (
    Path(__file__).resolve().parent / "rules" / "skirt_collider_thresholds.json"
)

VRM_EXTENSION_NAME = "VRMC_vrm"
SPRING_BONE_EXTENSION_NAME = "VRMC_springBone"
VRM_SPEC_VERSION = "1.0"

# glTF 2.0 component types
COMPONENT_BYTE = 5120
COMPONENT_UNSIGNED_BYTE = 5121
COMPONENT_SHORT = 5122
COMPONENT_UNSIGNED_SHORT = 5123
COMPONENT_UNSIGNED_INT = 5125
COMPONENT_FLOAT = 5126

_COMPONENT_STRUCT_FMT: dict[int, tuple[str, int]] = {
    COMPONENT_BYTE: ("b", 1),
    COMPONENT_UNSIGNED_BYTE: ("B", 1),
    COMPONENT_SHORT: ("h", 2),
    COMPONENT_UNSIGNED_SHORT: ("H", 2),
    COMPONENT_UNSIGNED_INT: ("I", 4),
    COMPONENT_FLOAT: ("f", 4),
}

_ACCESSOR_TYPE_COUNTS: dict[str, int] = {
    "SCALAR": 1,
    "VEC2": 2,
    "VEC3": 3,
    "VEC4": 4,
    "MAT2": 4,
    "MAT3": 9,
    "MAT4": 16,
}

_MATRIX_SINGULAR_EPS = 1e-12
_VECTOR_EPS = 1e-12
_ROUND_DIGITS = 6

# Humanoid bone aliases for bare glTF inputs lacking VRMC_vrm / VRM metadata.
_HUMANOID_BONE_ALIASES: dict[str, tuple[str, ...]] = {
    "hips": ("hips", "pelvis", "hip", "rootbone"),
    "spine": ("spine", "spine1", "spine01"),
    "chest": ("chest", "spine2", "spine02"),
    "upperChest": ("upperchest", "spine3", "spine03"),
    "neck": ("neck", "neck1"),
    "head": ("head",),
    "leftShoulder": ("leftshoulder", "shoulderl", "lshoulder", "leftclavicle", "claviclel"),
    "leftUpperArm": ("leftupperarm", "upperarml", "lupperarm", "leftarm", "arml", "larm"),
    "leftLowerArm": ("leftlowerarm", "lowerarml", "llowerarm", "leftforearm", "forearml"),
    "leftHand": ("lefthand", "handl", "lhand", "leftwrist", "wristl"),
    "rightShoulder": ("rightshoulder", "shoulderr", "rshoulder", "rightclavicle", "clavicler"),
    "rightUpperArm": ("rightupperarm", "upperarmr", "rupperarm", "rightarm", "armr", "rarm"),
    "rightLowerArm": ("rightlowerarm", "lowerarmr", "rlowerarm", "rightforearm", "forearmr"),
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
    "leftToes": ("lefttoes", "lefttoebase", "toel", "toesl", "ltoe"),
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
    "rightToes": ("righttoes", "righttoebase", "toer", "toesr", "rtoe"),
}

_SKIRT_GROUP_NAMES: dict[str, str] = {
    "hips": "auto_skirt_hips",
    "left_leg": "auto_skirt_left_leg",
    "right_leg": "auto_skirt_right_leg",
}


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class SkirtColliderError(ValueError):
    """Base error raised by convert_skirt_collider."""


class SkirtColliderInputError(SkirtColliderError):
    """Raised when input glTF JSON or file/path arguments are invalid."""


class SkirtColliderConfigError(SkirtColliderError):
    """Raised when the external thresholds JSON configuration is invalid."""


# ---------------------------------------------------------------------------
# Basic numeric & formatting helpers
# ---------------------------------------------------------------------------


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _round_float(value: float, digits: int = _ROUND_DIGITS) -> float:
    r = round(float(value), digits)
    return 0.0 if r == 0.0 else r


def _round_vec3(v: Sequence[float], digits: int = _ROUND_DIGITS) -> list[float]:
    return [_round_float(v[0], digits), _round_float(v[1], digits), _round_float(v[2], digits)]


def _percentile(values: Sequence[float], q: float) -> float:
    """Linear-interpolated percentile in [0, 1] (no external dependencies)."""
    if not values:
        raise ValueError("Cannot compute percentile of empty sequence.")
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return ordered[0]
    pos = max(0.0, min(1.0, float(q))) * (len(ordered) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return ordered[lo]
    frac = pos - lo
    return ordered[lo] * (1.0 - frac) + ordered[hi] * frac


def _node_label(nodes: Sequence[Mapping[str, Any]], idx: int) -> str:
    if 0 <= idx < len(nodes):
        name = nodes[idx].get("name")
        if isinstance(name, str) and name.strip():
            return name
    return f"node_{idx}"


# ---------------------------------------------------------------------------
# 3D vector & column-major 4x4 matrix math
# ---------------------------------------------------------------------------


def _vec3_sub(a: Sequence[float], b: Sequence[float]) -> tuple[float, float, float]:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _vec3_add(a: Sequence[float], b: Sequence[float]) -> tuple[float, float, float]:
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def _vec3_scale(a: Sequence[float], s: float) -> tuple[float, float, float]:
    return (a[0] * s, a[1] * s, a[2] * s)


def _vec3_dot(a: Sequence[float], b: Sequence[float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _vec3_norm(a: Sequence[float]) -> float:
    return math.sqrt(a[0] * a[0] + a[1] * a[1] + a[2] * a[2])


def _vec3_dist(a: Sequence[float], b: Sequence[float]) -> float:
    return _vec3_norm(_vec3_sub(a, b))


def _vec3_lerp(a: Sequence[float], b: Sequence[float], t: float) -> tuple[float, float, float]:
    return (
        a[0] + (b[0] - a[0]) * t,
        a[1] + (b[1] - a[1]) * t,
        a[2] + (b[2] - a[2]) * t,
    )


def _point_to_segment_distance_and_t(
    p: Sequence[float],
    a: Sequence[float],
    b: Sequence[float],
) -> tuple[float, float]:
    """Return ``(distance, clamped_t)`` from point ``p`` to segment ``a -> b``."""
    ab = _vec3_sub(b, a)
    ab_len_sq = _vec3_dot(ab, ab)
    if ab_len_sq <= _VECTOR_EPS:
        return _vec3_dist(p, a), 0.0
    t_raw = _vec3_dot(_vec3_sub(p, a), ab) / ab_len_sq
    t_clamped = max(0.0, min(1.0, t_raw))
    closest = _vec3_add(a, _vec3_scale(ab, t_clamped))
    return _vec3_dist(p, closest), t_clamped


def _mat4_identity() -> list[float]:
    return [
        1.0, 0.0, 0.0, 0.0,
        0.0, 1.0, 0.0, 0.0,
        0.0, 0.0, 1.0, 0.0,
        0.0, 0.0, 0.0, 1.0,
    ]


def _mat4_mul(a: Sequence[float], b: Sequence[float]) -> list[float]:
    """Multiply two column-major 4x4 matrices ``a @ b``."""
    out = [0.0] * 16
    for col in range(4):
        c4 = col * 4
        b0, b1, b2, b3 = b[c4], b[c4 + 1], b[c4 + 2], b[c4 + 3]
        for row in range(4):
            out[c4 + row] = (
                a[row] * b0
                + a[4 + row] * b1
                + a[8 + row] * b2
                + a[12 + row] * b3
            )
    return out


def _mat4_from_trs(
    translation: Sequence[float],
    rotation: Sequence[float],
    scale: Sequence[float],
) -> list[float]:
    tx, ty, tz = float(translation[0]), float(translation[1]), float(translation[2])
    qx, qy, qz, qw = (
        float(rotation[0]),
        float(rotation[1]),
        float(rotation[2]),
        float(rotation[3]),
    )
    q_norm = math.sqrt(qx * qx + qy * qy + qz * qz + qw * qw)
    if q_norm > _VECTOR_EPS:
        qx, qy, qz, qw = qx / q_norm, qy / q_norm, qz / q_norm, qw / q_norm
    else:
        qx, qy, qz, qw = 0.0, 0.0, 0.0, 1.0

    sx, sy, sz = float(scale[0]), float(scale[1]), float(scale[2])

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


def _mat4_inverse(m: Sequence[float]) -> list[float]:
    """Invert a column-major 4x4 matrix using Gauss-Jordan elimination."""
    aug = [
        [float(m[col * 4 + row]) for col in range(4)]
        + [1.0 if row == j else 0.0 for j in range(4)]
        for row in range(4)
    ]
    for col in range(4):
        pivot_row = max(range(col, 4), key=lambda r: abs(aug[r][col]))
        pivot_val = aug[pivot_row][col]
        if abs(pivot_val) < _MATRIX_SINGULAR_EPS:
            raise SkirtColliderInputError("Encountered singular 4x4 transform matrix.")
        if pivot_row != col:
            aug[col], aug[pivot_row] = aug[pivot_row], aug[col]
        inv_p = 1.0 / aug[col][col]
        aug[col] = [v * inv_p for v in aug[col]]
        for r in range(4):
            if r != col:
                factor = aug[r][col]
                if factor != 0.0:
                    aug[r] = [aug[r][k] - factor * aug[col][k] for k in range(8)]
    out = [0.0] * 16
    for col in range(4):
        for row in range(4):
            out[col * 4 + row] = aug[row][4 + col]
    return out


def _mat4_transform_point(m: Sequence[float], p: Sequence[float]) -> tuple[float, float, float]:
    x, y, z = float(p[0]), float(p[1]), float(p[2])
    return (
        m[0] * x + m[4] * y + m[8] * z + m[12],
        m[1] * x + m[5] * y + m[9] * z + m[13],
        m[2] * x + m[6] * y + m[10] * z + m[14],
    )


def _mat4_avg_scale(m: Sequence[float]) -> float:
    sx = math.sqrt(m[0] * m[0] + m[1] * m[1] + m[2] * m[2])
    sy = math.sqrt(m[4] * m[4] + m[5] * m[5] + m[6] * m[6])
    sz = math.sqrt(m[8] * m[8] + m[9] * m[9] + m[10] * m[10])
    avg = (sx + sy + sz) / 3.0
    return avg if avg > _VECTOR_EPS else 1.0


def _node_local_matrix(node: Mapping[str, Any], node_idx: int) -> list[float]:
    if "matrix" in node:
        mat = node["matrix"]
        if not isinstance(mat, list) or len(mat) != 16 or not all(_is_number(v) for v in mat):
            raise SkirtColliderInputError(
                f"nodes[{node_idx}].matrix must be a list of 16 finite numbers."
            )
        return [float(v) for v in mat]

    t = node.get("translation", [0.0, 0.0, 0.0])
    r = node.get("rotation", [0.0, 0.0, 0.0, 1.0])
    s = node.get("scale", [1.0, 1.0, 1.0])
    if not isinstance(t, list) or len(t) != 3 or not all(_is_number(v) for v in t):
        raise SkirtColliderInputError(
            f"nodes[{node_idx}].translation must be a list of 3 finite numbers."
        )
    if not isinstance(r, list) or len(r) != 4 or not all(_is_number(v) for v in r):
        raise SkirtColliderInputError(
            f"nodes[{node_idx}].rotation must be a list of 4 finite numbers."
        )
    if not isinstance(s, list) or len(s) != 3 or not all(_is_number(v) for v in s):
        raise SkirtColliderInputError(
            f"nodes[{node_idx}].scale must be a list of 3 finite numbers."
        )
    return _mat4_from_trs(t, r, s)


# ---------------------------------------------------------------------------
# External JSON configuration validation & loading
# ---------------------------------------------------------------------------


def _check_float_range(
    value: Any,
    path: str,
    *,
    min_val: float | None = None,
    max_val: float | None = None,
    strict_min: bool = False,
) -> float:
    if not _is_number(value):
        raise SkirtColliderConfigError(f"Config '{path}' must be a finite number.")
    fval = float(value)
    if min_val is not None:
        if strict_min and fval <= min_val:
            raise SkirtColliderConfigError(f"Config '{path}' must be > {min_val}, got {fval}.")
        if not strict_min and fval < min_val:
            raise SkirtColliderConfigError(f"Config '{path}' must be >= {min_val}, got {fval}.")
    if max_val is not None and fval > max_val:
        raise SkirtColliderConfigError(f"Config '{path}' must be <= {max_val}, got {fval}.")
    return fval


def _check_bool(value: Any, path: str) -> bool:
    if not isinstance(value, bool):
        raise SkirtColliderConfigError(f"Config '{path}' must be a boolean.")
    return value


def _check_int_min(value: Any, path: str, min_val: int) -> int:
    if not _is_int(value) or int(value) < min_val:
        raise SkirtColliderConfigError(f"Config '{path}' must be an integer >= {min_val}.")
    return int(value)


def _check_str_list(value: Any, path: str, *, allow_empty: bool = False) -> list[str]:
    if not isinstance(value, list) or not all(
        isinstance(x, str) and x.strip() != "" for x in value
    ):
        raise SkirtColliderConfigError(
            f"Config '{path}' must be a list of non-empty strings."
        )
    if not allow_empty and len(value) == 0:
        raise SkirtColliderConfigError(f"Config '{path}' must not be empty.")
    return [str(x) for x in value]


def _require_section(parent: Mapping[str, Any], key: str, path: str) -> Mapping[str, Any]:
    val = parent.get(key)
    if not isinstance(val, Mapping):
        raise SkirtColliderConfigError(f"Config '{path}' must be an object.")
    return val

def validate_thresholds(config: Any) -> dict[str, Any]:
    """Validate and return a normalized copy of the skirt collider thresholds config."""
    if not isinstance(config, Mapping):
        raise SkirtColliderConfigError("Thresholds config must be a JSON object.")

    schema_ver = config.get("schema_version")
    if not _is_int(schema_ver) or int(schema_ver) not in CONFIG_SCHEMA_VERSIONS:
        raise SkirtColliderConfigError(
            f"Unsupported config schema_version: {schema_ver!r} "
            f"(supported: {sorted(CONFIG_SCHEMA_VERSIONS)})."
        )

    det_raw = _require_section(config, "detection", "detection")
    min_j = _check_int_min(det_raw.get("min_chain_joints"), "detection.min_chain_joints", 2)
    max_j = _check_int_min(det_raw.get("max_chain_joints"), "detection.max_chain_joints", min_j)
    min_len = _check_float_range(
        det_raw.get("min_chain_length_m"), "detection.min_chain_length_m", min_val=0.0
    )
    inherit_kw = _check_bool(
        det_raw.get("inherit_container_skirt_keywords"),
        "detection.inherit_container_skirt_keywords",
    )
    conf_down = _check_float_range(
        det_raw.get("confirmed_downward_ratio_min"),
        "detection.confirmed_downward_ratio_min",
        min_val=-1.0,
        max_val=1.0,
    )
    amb_down = _check_float_range(
        det_raw.get("ambiguous_downward_ratio_min"),
        "detection.ambiguous_downward_ratio_min",
        min_val=-1.0,
        max_val=1.0,
    )
    if amb_down > conf_down:
        raise SkirtColliderConfigError(
            "Config 'detection.ambiguous_downward_ratio_min' must be <= "
            "'detection.confirmed_downward_ratio_min'."
        )
    min_rad = _check_float_range(
        det_raw.get("min_root_radial_distance_m"),
        "detection.min_root_radial_distance_m",
        min_val=0.0,
    )
    max_rad = _check_float_range(
        det_raw.get("max_root_radial_distance_m"),
        "detection.max_root_radial_distance_m",
        min_val=min_rad,
        strict_min=True,
    )
    amb_rad_max = _check_float_range(
        det_raw.get("ambiguous_root_radial_max_m"),
        "detection.ambiguous_root_radial_max_m",
        min_val=0.0,
        strict_min=True,
    )
    det_out = {
        "min_chain_joints": min_j,
        "max_chain_joints": max_j,
        "min_chain_length_m": min_len,
        "inherit_container_skirt_keywords": inherit_kw,
        "confirmed_downward_ratio_min": conf_down,
        "ambiguous_downward_ratio_min": amb_down,
        "min_root_radial_distance_m": min_rad,
        "max_root_radial_distance_m": max_rad,
        "ambiguous_root_radial_max_m": amb_rad_max,
        "skirt_keywords": _check_str_list(
            det_raw.get("skirt_keywords"), "detection.skirt_keywords"
        ),
        "ambiguous_cloth_keywords": _check_str_list(
            det_raw.get("ambiguous_cloth_keywords"),
            "detection.ambiguous_cloth_keywords",
            allow_empty=True,
        ),
        "non_skirt_keywords": _check_str_list(
            det_raw.get("non_skirt_keywords"),
            "detection.non_skirt_keywords",
            allow_empty=True,
        ),
        "helper_keywords": _check_str_list(
            det_raw.get("helper_keywords"),
            "detection.helper_keywords",
            allow_empty=True,
        ),
        "basis": str(det_raw.get("basis", "")),
    }

    ve_raw = _require_section(config, "vertex_estimation", "vertex_estimation")
    ax_min = _check_float_range(
        ve_raw.get("axial_min_ratio"), "vertex_estimation.axial_min_ratio", min_val=-2.0, max_val=1.0
    )
    ax_max = _check_float_range(
        ve_raw.get("axial_max_ratio"), "vertex_estimation.axial_max_ratio", min_val=0.0, max_val=3.0
    )
    if ax_min >= ax_max:
        raise SkirtColliderConfigError(
            "Config 'vertex_estimation.axial_min_ratio' must be < 'axial_max_ratio'."
        )
    y_top_pct = _check_float_range(
        ve_raw.get("skirt_top_y_percentile"),
        "vertex_estimation.skirt_top_y_percentile",
        min_val=0.0,
        max_val=1.0,
    )
    y_bot_pct = _check_float_range(
        ve_raw.get("skirt_bottom_y_percentile"),
        "vertex_estimation.skirt_bottom_y_percentile",
        min_val=0.0,
        max_val=1.0,
    )
    if y_bot_pct >= y_top_pct:
        raise SkirtColliderConfigError(
            "Config 'vertex_estimation.skirt_bottom_y_percentile' must be < "
            "'skirt_top_y_percentile'."
        )
    r_in_pct = _check_float_range(
        ve_raw.get("skirt_inner_radius_percentile"),
        "vertex_estimation.skirt_inner_radius_percentile",
        min_val=0.0,
        max_val=1.0,
    )
    r_out_pct = _check_float_range(
        ve_raw.get("skirt_outer_radius_percentile"),
        "vertex_estimation.skirt_outer_radius_percentile",
        min_val=0.0,
        max_val=1.0,
    )
    if r_in_pct > r_out_pct:
        raise SkirtColliderConfigError(
            "Config 'vertex_estimation.skirt_inner_radius_percentile' must be <= "
            "'skirt_outer_radius_percentile'."
        )
    ve_out = {
        "min_bone_weight": _check_float_range(
            ve_raw.get("min_bone_weight"),
            "vertex_estimation.min_bone_weight",
            min_val=0.0,
            max_val=1.0,
            strict_min=True,
        ),
        "min_vertex_count": _check_int_min(
            ve_raw.get("min_vertex_count"), "vertex_estimation.min_vertex_count", 1
        ),
        "axial_min_ratio": ax_min,
        "axial_max_ratio": ax_max,
        "skirt_top_y_percentile": y_top_pct,
        "skirt_bottom_y_percentile": y_bot_pct,
        "skirt_inner_radius_percentile": r_in_pct,
        "skirt_outer_radius_percentile": r_out_pct,
        "skirt_leg_clearance_percentile": _check_float_range(
            ve_raw.get("skirt_leg_clearance_percentile"),
            "vertex_estimation.skirt_leg_clearance_percentile",
            min_val=0.0,
            max_val=1.0,
        ),
        "leg_body_radius_percentile": _check_float_range(
            ve_raw.get("leg_body_radius_percentile"),
            "vertex_estimation.leg_body_radius_percentile",
            min_val=0.0,
            max_val=1.0,
        ),
        "hips_body_radius_percentile": _check_float_range(
            ve_raw.get("hips_body_radius_percentile"),
            "vertex_estimation.hips_body_radius_percentile",
            min_val=0.0,
            max_val=1.0,
        ),
        "basis": str(ve_raw.get("basis", "")),
    }

    col_raw = _require_section(config, "colliders", "colliders")
    hb_raw = _require_section(col_raw, "hips_bridge", "colliders.hips_bridge")
    hb_min = _check_float_range(
        hb_raw.get("min_radius_m"), "colliders.hips_bridge.min_radius_m", min_val=0.0, strict_min=True
    )
    hb_max = _check_float_range(
        hb_raw.get("max_radius_m"), "colliders.hips_bridge.max_radius_m", min_val=hb_min
    )
    hb_out = {
        "enabled": _check_bool(hb_raw.get("enabled"), "colliders.hips_bridge.enabled"),
        "bridge_vertical_ratio": _check_float_range(
            hb_raw.get("bridge_vertical_ratio"),
            "colliders.hips_bridge.bridge_vertical_ratio",
            min_val=0.0,
            max_val=1.5,
        ),
        "bridge_leg_blend_ratio": _check_float_range(
            hb_raw.get("bridge_leg_blend_ratio"),
            "colliders.hips_bridge.bridge_leg_blend_ratio",
            min_val=0.0,
            max_val=1.5,
        ),
        "interference_margin_ratio": _check_float_range(
            hb_raw.get("interference_margin_ratio"),
            "colliders.hips_bridge.interference_margin_ratio",
            min_val=0.0,
            max_val=1.0,
        ),
        "interference_padding_m": _check_float_range(
            hb_raw.get("interference_padding_m"),
            "colliders.hips_bridge.interference_padding_m",
            min_val=0.0,
            max_val=0.2,
        ),
        "fallback_radius_m": _check_float_range(
            hb_raw.get("fallback_radius_m"),
            "colliders.hips_bridge.fallback_radius_m",
            min_val=0.0,
            strict_min=True,
        ),
        "min_radius_m": hb_min,
        "max_radius_m": hb_max,
        "basis": str(hb_raw.get("basis", "")),
    }

    def _validate_leg_part(section_key: str) -> dict[str, Any]:
        p_path = f"colliders.{section_key}"
        p_raw = _require_section(col_raw, section_key, p_path)
        p_min = _check_float_range(
            p_raw.get("min_radius_m"), f"{p_path}.min_radius_m", min_val=0.0, strict_min=True
        )
        p_max = _check_float_range(
            p_raw.get("max_radius_m"), f"{p_path}.max_radius_m", min_val=p_min
        )
        return {
            "enabled": _check_bool(p_raw.get("enabled"), f"{p_path}.enabled"),
            "min_overlap_ratio": _check_float_range(
                p_raw.get("min_overlap_ratio"),
                f"{p_path}.min_overlap_ratio",
                min_val=0.0,
                max_val=1.0,
            ),
            "axial_pad_ratio": _check_float_range(
                p_raw.get("axial_pad_ratio"),
                f"{p_path}.axial_pad_ratio",
                min_val=0.0,
                max_val=0.5,
            ),
            "interference_margin_ratio": _check_float_range(
                p_raw.get("interference_margin_ratio"),
                f"{p_path}.interference_margin_ratio",
                min_val=0.0,
                max_val=1.0,
            ),
            "interference_padding_m": _check_float_range(
                p_raw.get("interference_padding_m"),
                f"{p_path}.interference_padding_m",
                min_val=0.0,
                max_val=0.2,
            ),
            "fallback_radius_length_ratio": _check_float_range(
                p_raw.get("fallback_radius_length_ratio"),
                f"{p_path}.fallback_radius_length_ratio",
                min_val=0.0,
                max_val=1.0,
                strict_min=True,
            ),
            "min_radius_m": p_min,
            "max_radius_m": p_max,
            "basis": str(p_raw.get("basis", "")),
        }

    ul_out = _validate_leg_part("upper_leg")
    ll_out = _validate_leg_part("lower_leg")

    hc_raw = _require_section(col_raw, "hips_core_fallback", "colliders.hips_core_fallback")
    hc_min = _check_float_range(
        hc_raw.get("min_radius_m"),
        "colliders.hips_core_fallback.min_radius_m",
        min_val=0.0,
        strict_min=True,
    )
    hc_max = _check_float_range(
        hc_raw.get("max_radius_m"),
        "colliders.hips_core_fallback.max_radius_m",
        min_val=hc_min,
    )
    hc_out = {
        "enabled": _check_bool(hc_raw.get("enabled"), "colliders.hips_core_fallback.enabled"),
        "radius_inset_ratio": _check_float_range(
            hc_raw.get("radius_inset_ratio"),
            "colliders.hips_core_fallback.radius_inset_ratio",
            min_val=0.0,
            max_val=0.5,
        ),
        "fallback_radius_m": _check_float_range(
            hc_raw.get("fallback_radius_m"),
            "colliders.hips_core_fallback.fallback_radius_m",
            min_val=0.0,
            strict_min=True,
        ),
        "min_radius_m": hc_min,
        "max_radius_m": hc_max,
        "basis": str(hc_raw.get("basis", "")),
    }

    col_out = {
        "create_collider_groups": _check_bool(
            col_raw.get("create_collider_groups"), "colliders.create_collider_groups"
        ),
        "overlap_vertical_margin_m": _check_float_range(
            col_raw.get("overlap_vertical_margin_m"),
            "colliders.overlap_vertical_margin_m",
            min_val=0.0,
            max_val=0.5,
        ),
        "min_segment_length_m": _check_float_range(
            col_raw.get("min_segment_length_m"),
            "colliders.min_segment_length_m",
            min_val=0.0,
            strict_min=True,
        ),
        "skirt_cloth_inset_m": _check_float_range(
            col_raw.get("skirt_cloth_inset_m"),
            "colliders.skirt_cloth_inset_m",
            min_val=0.0,
            max_val=0.2,
        ),
        "tight_skirt_max_extra_m": _check_float_range(
            col_raw.get("tight_skirt_max_extra_m"),
            "colliders.tight_skirt_max_extra_m",
            min_val=0.0,
            max_val=0.2,
        ),
        "existing_match_distance_m": _check_float_range(
            col_raw.get("existing_match_distance_m"),
            "colliders.existing_match_distance_m",
            min_val=0.0,
            max_val=0.5,
        ),
        "existing_match_radius_tolerance_m": _check_float_range(
            col_raw.get("existing_match_radius_tolerance_m"),
            "colliders.existing_match_radius_tolerance_m",
            min_val=0.0,
            max_val=0.2,
        ),
        "hips_bridge": hb_out,
        "upper_leg": ul_out,
        "lower_leg": ll_out,
        "hips_core_fallback": hc_out,
        "basis": str(col_raw.get("basis", "")),
    }

    return {
        "schema_version": int(schema_ver),
        "description": str(config.get("description", "")),
        "detection": det_out,
        "vertex_estimation": ve_out,
        "colliders": col_out,
    }


def load_thresholds(config_path: str | Path | None = None) -> dict[str, Any]:
    """Load and validate external skirt collider thresholds JSON."""
    path = Path(config_path) if config_path is not None else DEFAULT_CONFIG_PATH
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SkirtColliderConfigError(
            f"Failed to read thresholds config '{path}': {exc}"
        ) from exc
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise SkirtColliderConfigError(
            f"Invalid JSON in thresholds config '{path}': {exc}"
        ) from exc
    return validate_thresholds(parsed)

# ---------------------------------------------------------------------------
# glTF validation, hierarchy, and buffer/accessor decoding
# ---------------------------------------------------------------------------


def validate_gltf(gltf: Any) -> None:
    """Validate structural integrity of a glTF 2.0 JSON dict."""
    if not isinstance(gltf, Mapping):
        raise SkirtColliderInputError("glTF input must be a JSON object (dict).")

    asset = gltf.get("asset")
    if not isinstance(asset, Mapping):
        raise SkirtColliderInputError("glTF input missing required 'asset' object.")
    version = asset.get("version")
    if not isinstance(version, str) or not version.startswith("2."):
        raise SkirtColliderInputError(
            f"Unsupported glTF asset.version: {version!r} (expected '2.x')."
        )

    nodes = gltf.get("nodes")
    if not isinstance(nodes, list):
        raise SkirtColliderInputError("glTF input missing required 'nodes' list.")
    n_count = len(nodes)
    for idx, node in enumerate(nodes):
        if not isinstance(node, Mapping):
            raise SkirtColliderInputError(f"nodes[{idx}] must be an object.")
        _node_local_matrix(node, idx)
        if "children" in node:
            ch = node["children"]
            if not isinstance(ch, list):
                raise SkirtColliderInputError(f"nodes[{idx}].children must be a list.")
            for c_idx in ch:
                if not _is_int(c_idx) or not (0 <= int(c_idx) < n_count):
                    raise SkirtColliderInputError(
                        f"nodes[{idx}].children contains out-of-range index {c_idx!r}."
                    )
                if int(c_idx) == idx:
                    raise SkirtColliderInputError(
                        f"nodes[{idx}] cannot reference itself as a child."
                    )

    _build_node_hierarchy(nodes)

    for list_key in ("buffers", "bufferViews", "accessors", "meshes", "skins"):
        if list_key in gltf and not isinstance(gltf[list_key], list):
            raise SkirtColliderInputError(f"glTF '{list_key}' must be a list when present.")

    mesh_count = len(gltf["meshes"]) if isinstance(gltf.get("meshes"), list) else 0
    skin_count = len(gltf["skins"]) if isinstance(gltf.get("skins"), list) else 0
    for idx, node in enumerate(nodes):
        if "mesh" in node:
            m_idx = node["mesh"]
            if not _is_int(m_idx) or not (0 <= int(m_idx) < mesh_count):
                raise SkirtColliderInputError(
                    f"nodes[{idx}].mesh index {m_idx!r} out of range."
                )
        if "skin" in node:
            s_idx = node["skin"]
            if not _is_int(s_idx) or not (0 <= int(s_idx) < skin_count):
                raise SkirtColliderInputError(
                    f"nodes[{idx}].skin index {s_idx!r} out of range."
                )

    if "extensions" in gltf:
        exts = gltf["extensions"]
        if not isinstance(exts, Mapping):
            raise SkirtColliderInputError("glTF 'extensions' must be an object when present.")
        sb = exts.get(SPRING_BONE_EXTENSION_NAME)
        if sb is not None:
            if not isinstance(sb, Mapping):
                raise SkirtColliderInputError(
                    f"extensions.{SPRING_BONE_EXTENSION_NAME} must be an object."
                )
            for sb_key in ("colliders", "colliderGroups", "springs"):
                if sb_key in sb and not isinstance(sb[sb_key], list):
                    raise SkirtColliderInputError(
                        f"extensions.{SPRING_BONE_EXTENSION_NAME}.{sb_key} must be a list."
                    )


def _build_node_hierarchy(
    nodes: Sequence[Mapping[str, Any]],
) -> tuple[dict[int, int], dict[int, list[int]]]:
    n_count = len(nodes)
    parent_map: dict[int, int] = {}
    children_map: dict[int, list[int]] = {i: [] for i in range(n_count)}

    for idx, node in enumerate(nodes):
        raw_ch = node.get("children")
        if not isinstance(raw_ch, list):
            continue
        seen_local: set[int] = set()
        for c in raw_ch:
            ci = int(c)
            if ci in seen_local:
                raise SkirtColliderInputError(
                    f"nodes[{idx}].children contains duplicate child index {ci}."
                )
            seen_local.add(ci)
            if ci in parent_map:
                raise SkirtColliderInputError(
                    f"Node {ci} has multiple parents ({parent_map[ci]} and {idx})."
                )
            parent_map[ci] = idx
            children_map[idx].append(ci)

    state = [0] * n_count
    for start in range(n_count):
        if state[start] != 0:
            continue
        cur: int | None = start
        path_stack: list[int] = []
        while cur is not None:
            if state[cur] == 1:
                raise SkirtColliderInputError(
                    f"Node hierarchy contains a cycle involving node {cur}."
                )
            if state[cur] == 2:
                break
            state[cur] = 1
            path_stack.append(cur)
            cur = parent_map.get(cur)
        for visited in path_stack:
            state[visited] = 2

    return parent_map, children_map


def _compute_world_matrices(
    nodes: Sequence[Mapping[str, Any]],
    parent_map: Mapping[int, int],
) -> list[list[float]]:
    n_count = len(nodes)
    locals_m = [_node_local_matrix(nodes[i], i) for i in range(n_count)]
    worlds: list[list[float] | None] = [None] * n_count

    def _resolve(idx: int) -> list[float]:
        cached = worlds[idx]
        if cached is not None:
            return cached
        p = parent_map.get(idx)
        w = locals_m[idx] if p is None else _mat4_mul(_resolve(p), locals_m[idx])
        worlds[idx] = w
        return w

    return [_resolve(i) for i in range(n_count)]


def _decode_buffers(gltf: Mapping[str, Any]) -> list[bytes]:
    raw_buffers = gltf.get("buffers")
    if not isinstance(raw_buffers, list):
        return []
    out: list[bytes] = []
    for idx, buf in enumerate(raw_buffers):
        if not isinstance(buf, Mapping):
            raise SkirtColliderInputError(f"buffers[{idx}] must be an object.")
        uri = buf.get("uri")
        if uri is None:
            out.append(b"")
            continue
        if not isinstance(uri, str):
            raise SkirtColliderInputError(f"buffers[{idx}].uri must be a string.")
        if uri.startswith("data:"):
            comma = uri.find(",")
            if comma < 0:
                raise SkirtColliderInputError(
                    f"buffers[{idx}].uri is a malformed data URI."
                )
            header = uri[:comma].lower()
            payload = uri[comma + 1 :]
            if ";base64" not in header:
                raise SkirtColliderInputError(
                    f"buffers[{idx}].uri must be base64-encoded."
                )
            try:
                decoded = base64.b64decode(payload, validate=True)
            except Exception as exc:
                raise SkirtColliderInputError(
                    f"buffers[{idx}].uri contains invalid base64 data: {exc}"
                ) from exc
            byte_len = buf.get("byteLength")
            if _is_int(byte_len) and int(byte_len) > len(decoded):
                raise SkirtColliderInputError(
                    f"buffers[{idx}] decoded length ({len(decoded)}) < byteLength ({byte_len})."
                )
            out.append(decoded)
        else:
            out.append(b"")
    return out


def _dequantize_component(val: int | float, comp_type: int, normalized: bool) -> float:
    if not normalized:
        return float(val)
    if comp_type == COMPONENT_UNSIGNED_BYTE:
        return float(val) / 255.0
    if comp_type == COMPONENT_UNSIGNED_SHORT:
        return float(val) / 65535.0
    if comp_type == COMPONENT_BYTE:
        return max(float(val) / 127.0, -1.0)
    if comp_type == COMPONENT_SHORT:
        return max(float(val) / 32767.0, -1.0)
    return float(val)


def _read_accessor(
    gltf: Mapping[str, Any],
    decoded_buffers: Sequence[bytes],
    accessor_idx: int,
    *,
    expected_types: frozenset[str] | None = None,
) -> list[tuple[float, ...]]:
    accessors = gltf.get("accessors")
    if not isinstance(accessors, list) or not (0 <= accessor_idx < len(accessors)):
        raise SkirtColliderInputError(f"Accessor index {accessor_idx} out of range.")
    acc = accessors[accessor_idx]
    if not isinstance(acc, Mapping):
        raise SkirtColliderInputError(f"accessors[{accessor_idx}] must be an object.")

    acc_type = acc.get("type")
    if not isinstance(acc_type, str) or acc_type not in _ACCESSOR_TYPE_COUNTS:
        raise SkirtColliderInputError(
            f"accessors[{accessor_idx}].type is invalid: {acc_type!r}."
        )
    if expected_types is not None and acc_type not in expected_types:
        raise SkirtColliderInputError(
            f"accessors[{accessor_idx}].type must be one of {sorted(expected_types)}, got {acc_type!r}."
        )
    comp_type = acc.get("componentType")
    if not _is_int(comp_type) or int(comp_type) not in _COMPONENT_STRUCT_FMT:
        raise SkirtColliderInputError(
            f"accessors[{accessor_idx}].componentType is invalid: {comp_type!r}."
        )
    comp_type_i = int(comp_type)
    count = acc.get("count")
    if not _is_int(count) or int(count) < 0:
        raise SkirtColliderInputError(
            f"accessors[{accessor_idx}].count must be a non-negative integer."
        )
    count_i = int(count)
    n_comps = _ACCESSOR_TYPE_COUNTS[acc_type]
    if count_i == 0:
        return []

    bv_idx = acc.get("bufferView")
    if bv_idx is None:
        return [tuple(0.0 for _ in range(n_comps)) for _ in range(count_i)]
    buffer_views = gltf.get("bufferViews")
    if (
        not isinstance(buffer_views, list)
        or not _is_int(bv_idx)
        or not (0 <= int(bv_idx) < len(buffer_views))
    ):
        raise SkirtColliderInputError(
            f"accessors[{accessor_idx}].bufferView index {bv_idx!r} out of range."
        )
    bv = buffer_views[int(bv_idx)]
    if not isinstance(bv, Mapping):
        raise SkirtColliderInputError(f"bufferViews[{bv_idx}] must be an object.")
    buf_idx = bv.get("buffer")
    if not _is_int(buf_idx) or not (0 <= int(buf_idx) < len(decoded_buffers)):
        raise SkirtColliderInputError(
            f"bufferViews[{bv_idx}].buffer index {buf_idx!r} out of range."
        )
    buf_bytes = decoded_buffers[int(buf_idx)]
    if not buf_bytes:
        return []

    bv_offset = int(bv.get("byteOffset", 0))
    bv_length = bv.get("byteLength")
    if not _is_int(bv_length) or int(bv_length) < 0:
        raise SkirtColliderInputError(f"bufferViews[{bv_idx}].byteLength is invalid.")
    bv_length_i = int(bv_length)
    acc_offset = int(acc.get("byteOffset", 0))
    if bv_offset < 0 or acc_offset < 0:
        raise SkirtColliderInputError(
            f"Negative byteOffset in accessor {accessor_idx} or bufferView {bv_idx}."
        )

    fmt_char, comp_size = _COMPONENT_STRUCT_FMT[comp_type_i]
    elem_size = comp_size * n_comps
    raw_stride = bv.get("byteStride")
    if raw_stride is not None:
        if not _is_int(raw_stride) or int(raw_stride) < elem_size:
            raise SkirtColliderInputError(
                f"bufferViews[{bv_idx}].byteStride ({raw_stride}) < element size ({elem_size})."
            )
        stride = int(raw_stride)
    else:
        stride = elem_size

    end_needed = bv_offset + acc_offset + (count_i - 1) * stride + elem_size
    if end_needed > len(buf_bytes) or (acc_offset + (count_i - 1) * stride + elem_size) > bv_length_i:
        raise SkirtColliderInputError(
            f"accessors[{accessor_idx}] exceeds bufferView/buffer bounds."
        )

    normalized = bool(acc.get("normalized", False))
    unpack_fmt = "<" + fmt_char * n_comps
    results: list[tuple[float, ...]] = []
    base = bv_offset + acc_offset
    for i in range(count_i):
        pos = base + i * stride
        raw_vals = struct.unpack_from(unpack_fmt, buf_bytes, pos)
        if comp_type_i == COMPONENT_FLOAT:
            vals = tuple(float(v) for v in raw_vals)
        elif normalized:
            vals = tuple(_dequantize_component(v, comp_type_i, True) for v in raw_vals)
        else:
            vals = tuple(float(v) for v in raw_vals)
        results.append(vals)
    return results


def _decode_skins(
    gltf: Mapping[str, Any],
    decoded_buffers: Sequence[bytes],
    n_nodes: int,
) -> list[tuple[list[int], list[list[float]] | None]]:
    skins = gltf.get("skins")
    if not isinstance(skins, list):
        return []
    out: list[tuple[list[int], list[list[float]] | None]] = []
    for s_idx, skin in enumerate(skins):
        if not isinstance(skin, Mapping):
            raise SkirtColliderInputError(f"skins[{s_idx}] must be an object.")
        raw_joints = skin.get("joints")
        if not isinstance(raw_joints, list):
            raise SkirtColliderInputError(f"skins[{s_idx}].joints must be a list.")
        joints: list[int] = []
        for j in raw_joints:
            if not _is_int(j) or not (0 <= int(j) < n_nodes):
                raise SkirtColliderInputError(
                    f"skins[{s_idx}].joints contains out-of-range node index {j!r}."
                )
            joints.append(int(j))
        ibms: list[list[float]] | None = None
        ibm_acc = skin.get("inverseBindMatrices")
        if ibm_acc is not None:
            if not _is_int(ibm_acc):
                raise SkirtColliderInputError(
                    f"skins[{s_idx}].inverseBindMatrices must be an integer."
                )
            mats = _read_accessor(
                gltf, decoded_buffers, int(ibm_acc), expected_types=frozenset({"MAT4"})
            )
            if mats:
                if len(mats) < len(joints):
                    raise SkirtColliderInputError(
                        f"skins[{s_idx}].inverseBindMatrices count ({len(mats)}) < joints ({len(joints)})."
                    )
                ibms = [list(m) for m in mats[: len(joints)]]
        out.append((joints, ibms))
    return out


# ---------------------------------------------------------------------------
# Humanoid bone resolution & bone-name tokenization
# ---------------------------------------------------------------------------


def _normalize_bone_alias(raw_name: str) -> str:
    s = raw_name.strip().lower()
    for prefix in (
        "mixamorig:",
        "mixamorig_",
        "j_bip_c_",
        "j_bip_l_",
        "j_bip_r_",
        "j_bip_",
        "bip01_",
        "bip001_",
        "def-",
        "def_",
        "org-",
        "mch-",
    ):
        if s.startswith(prefix):
            side_prefix = ""
            if prefix == "j_bip_l_":
                side_prefix = "left"
            elif prefix == "j_bip_r_":
                side_prefix = "right"
            s = side_prefix + s[len(prefix) :]
            break
    return re.sub(r"[^a-z0-9]+", "", s)


def _tokenize_bone_name(raw_name: str) -> tuple[list[str], str]:
    """Split a bone name into lowercase tokens (CamelCase + punctuation + JP aware)."""
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", raw_name)
    spaced = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", spaced)
    raw_tokens = re.findall(r"[A-Za-z0-9]+|[^\W\d_]+", spaced.lower())
    tokens: list[str] = []
    for tok in raw_tokens:
        m = re.fullmatch(r"([a-z]+)(\d+)", tok)
        if m:
            tokens.append(m.group(1))
            tokens.append(m.group(2))
        else:
            tokens.append(tok)
    compact = re.sub(r"[\s_\-:./\\]+", "", raw_name.lower())
    return tokens, compact


def _keyword_matches(keyword: str, tokens: Sequence[str], compact: str) -> bool:
    kw = keyword.strip().lower()
    if not kw:
        return False
    if not kw.isascii():
        return kw in compact
    if len(kw) <= 4:
        return kw in tokens
    return kw in tokens or kw in compact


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
    """Resolve humanoid bones via VRMC_vrm -> VRM 0.x -> node-name aliases."""
    n_count = len(nodes)
    bone_to_node: dict[str, int] = {}
    source = "none"

    exts = gltf.get("extensions") if isinstance(gltf.get("extensions"), Mapping) else {}
    vrm1 = exts.get(VRM_EXTENSION_NAME) if isinstance(exts, Mapping) else None
    if isinstance(vrm1, Mapping):
        hum = vrm1.get("humanoid")
        if isinstance(hum, Mapping) and isinstance(hum.get("humanBones"), Mapping):
            for b_name, entry in hum["humanBones"].items():
                if isinstance(entry, Mapping) and _is_int(entry.get("node")):
                    ni = int(entry["node"])
                    if 0 <= ni < n_count:
                        bone_to_node[str(b_name)] = ni
            if bone_to_node:
                source = VRM_EXTENSION_NAME

    if not bone_to_node:
        vrm0 = exts.get("VRM") if isinstance(exts, Mapping) else None
        if isinstance(vrm0, Mapping):
            hum0 = vrm0.get("humanoid")
            if isinstance(hum0, Mapping) and isinstance(hum0.get("humanBones"), list):
                for entry in hum0["humanBones"]:
                    if (
                        isinstance(entry, Mapping)
                        and isinstance(entry.get("bone"), str)
                        and _is_int(entry.get("node"))
                    ):
                        ni = int(entry["node"])
                        if 0 <= ni < n_count:
                            bone_to_node[entry["bone"]] = ni
                if bone_to_node:
                    source = "VRM"

    alias_lookup: dict[str, str] = {}
    for canonical, aliases in _HUMANOID_BONE_ALIASES.items():
        for al in aliases:
            alias_lookup[al] = canonical

    used_nodes = set(bone_to_node.values())
    alias_hits = 0
    for idx, node in enumerate(nodes):
        if idx in used_nodes:
            continue
        raw_name = node.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            continue
        norm = _normalize_bone_alias(raw_name)
        canonical = alias_lookup.get(norm)
        if canonical is not None and canonical not in bone_to_node:
            bone_to_node[canonical] = idx
            used_nodes.add(idx)
            alias_hits += 1

    if source == "none" and alias_hits > 0:
        source = "node_name_alias"

    node_to_bone = {ni: bn for bn, ni in bone_to_node.items()}
    return bone_to_node, node_to_bone, source


# ---------------------------------------------------------------------------
# Vertex collection (world & bone-local coordinates)
# ---------------------------------------------------------------------------


def _collect_skinned_and_rigid_vertices(
    gltf: Mapping[str, Any],
    *,
    nodes: Sequence[Mapping[str, Any]],
    parent_map: Mapping[int, int],
    world_matrices: Sequence[list[float]],
    skins_decoded: Sequence[tuple[list[int], list[list[float]] | None]],
    decoded_buffers: Sequence[bytes],
    min_bone_weight: float,
) -> tuple[
    dict[int, list[tuple[tuple[float, float, float], float]]],
    dict[int, list[tuple[tuple[float, float, float], float]]],
]:
    """Collect per-bone vertices in bone-local space and world space."""
    bone_local: dict[int, list[tuple[tuple[float, float, float], float]]] = {}
    bone_world: dict[int, list[tuple[tuple[float, float, float], float]]] = {}
    meshes = gltf.get("meshes")
    if not isinstance(meshes, list) or not meshes:
        return bone_local, bone_world

    world_inv_cache: dict[int, list[float]] = {}

    def _world_inv(idx: int) -> list[float]:
        inv = world_inv_cache.get(idx)
        if inv is None:
            inv = _mat4_inverse(world_matrices[idx])
            world_inv_cache[idx] = inv
        return inv

    for node_idx, node in enumerate(nodes):
        mesh_idx = node.get("mesh")
        if not _is_int(mesh_idx) or not (0 <= int(mesh_idx) < len(meshes)):
            continue
        mesh = meshes[int(mesh_idx)]
        if not isinstance(mesh, Mapping):
            continue
        prims = mesh.get("primitives")
        if not isinstance(prims, list):
            continue

        skin_idx = node.get("skin")
        has_skin = _is_int(skin_idx) and 0 <= int(skin_idx) < len(skins_decoded)
        w_mesh = world_matrices[node_idx]

        for prim in prims:
            if not isinstance(prim, Mapping):
                continue
            attrs = prim.get("attributes")
            if not isinstance(attrs, Mapping):
                continue
            pos_acc = attrs.get("POSITION")
            if not _is_int(pos_acc):
                continue
            positions = _read_accessor(
                gltf, decoded_buffers, int(pos_acc), expected_types=frozenset({"VEC3"})
            )
            if not positions:
                continue

            if has_skin:
                joints_list, ibms = skins_decoded[int(skin_idx)]
                jw_pairs: list[tuple[list[tuple[float, ...]], list[tuple[float, ...]]]] = []
                set_k = 0
                while f"JOINTS_{set_k}" in attrs and f"WEIGHTS_{set_k}" in attrs:
                    j_acc = attrs[f"JOINTS_{set_k}"]
                    w_acc = attrs[f"WEIGHTS_{set_k}"]
                    if _is_int(j_acc) and _is_int(w_acc):
                        j_vals = _read_accessor(
                            gltf, decoded_buffers, int(j_acc), expected_types=frozenset({"VEC4"})
                        )
                        w_vals = _read_accessor(
                            gltf, decoded_buffers, int(w_acc), expected_types=frozenset({"VEC4"})
                        )
                        if len(j_vals) == len(positions) and len(w_vals) == len(positions):
                            jw_pairs.append((j_vals, w_vals))
                    set_k += 1

                if jw_pairs:
                    for v_i, p_mesh in enumerate(positions):
                        v_bone_weights: dict[int, tuple[int, float]] = {}
                        for j_vals, w_vals in jw_pairs:
                            jv = j_vals[v_i]
                            wv = w_vals[v_i]
                            for slot in range(4):
                                wt = float(wv[slot])
                                if wt <= 0.0:
                                    continue
                                ji = int(round(jv[slot]))
                                if 0 <= ji < len(joints_list):
                                    b_node = joints_list[ji]
                                    prev = v_bone_weights.get(b_node)
                                    if prev is None:
                                        v_bone_weights[b_node] = (ji, wt)
                                    else:
                                        v_bone_weights[b_node] = (prev[0], prev[1] + wt)

                        for b_node, (ji, wt) in v_bone_weights.items():
                            if wt < min_bone_weight:
                                continue
                            if ibms is not None:
                                p_loc = _mat4_transform_point(ibms[ji], p_mesh)
                                p_wld = _mat4_transform_point(world_matrices[b_node], p_loc)
                            else:
                                p_wld = _mat4_transform_point(w_mesh, p_mesh)
                                p_loc = _mat4_transform_point(_world_inv(b_node), p_wld)
                            bone_local.setdefault(b_node, []).append((p_loc, wt))
                            bone_world.setdefault(b_node, []).append((p_wld, wt))
                    continue

            owner = node_idx
            w_owner_inv = _world_inv(owner)
            for p_mesh in positions:
                p_wld = _mat4_transform_point(w_mesh, p_mesh)
                p_loc = _mat4_transform_point(w_owner_inv, p_wld)
                bone_local.setdefault(owner, []).append((p_loc, 1.0))
                bone_world.setdefault(owner, []).append((p_wld, 1.0))

    return bone_local, bone_world

# ---------------------------------------------------------------------------
# Skirt chain detection & ambiguity classification
# ---------------------------------------------------------------------------


def _max_depth(
    node_idx: int,
    children_map: Mapping[int, Sequence[int]],
    stop_nodes: set[int],
) -> int:
    valid_children = [c for c in children_map.get(node_idx, ()) if c not in stop_nodes]
    if not valid_children:
        return 1
    return 1 + max(_max_depth(c, children_map, stop_nodes) for c in valid_children)


def _decompose_subtree_under_hips(
    root_idx: int,
    *,
    nodes: Sequence[Mapping[str, Any]],
    children_map: Mapping[int, Sequence[int]],
    stop_nodes: set[int],
    skirt_keywords: Sequence[str],
    inherit_container_kw: bool,
    inherited_skirt_kw: list[str],
    chains_out: list[tuple[list[int], list[str], int | None]],
    containers_out: list[dict[str, Any]],
) -> None:
    """Decompose a non-body subtree under hips into non-overlapping linear chains."""
    valid_children = [c for c in children_map.get(root_idx, ()) if c not in stop_nodes]
    root_name = _node_label(nodes, root_idx)
    root_skirt_kw = _find_matching_keywords(skirt_keywords, [root_name])

    if len(valid_children) >= 2:
        containers_out.append(
            {
                "root_node": root_idx,
                "root_name": root_name,
                "nodes": [root_idx],
                "node_names": [root_name],
                "status": "excluded",
                "status_label_ja": "対象外",
                "exclusion_code": "branch_container_node",
                "reason": (
                    f"Node '{root_name}' branches into {len(valid_children)} child subtrees "
                    "and is treated as a group container; child branches are evaluated individually."
                ),
            }
        )
        next_inherited = list(inherited_skirt_kw)
        if inherit_container_kw:
            for kw in root_skirt_kw:
                if kw not in next_inherited:
                    next_inherited.append(kw)
        for ch in valid_children:
            _decompose_subtree_under_hips(
                ch,
                nodes=nodes,
                children_map=children_map,
                stop_nodes=stop_nodes,
                skirt_keywords=skirt_keywords,
                inherit_container_kw=inherit_container_kw,
                inherited_skirt_kw=next_inherited,
                chains_out=chains_out,
                containers_out=containers_out,
            )
        return

    chain: list[int] = [root_idx]
    cur = root_idx
    while True:
        cur_children = [c for c in children_map.get(cur, ()) if c not in stop_nodes]
        if not cur_children:
            break
        if len(cur_children) == 1:
            nxt = cur_children[0]
            chain.append(nxt)
            cur = nxt
        else:
            ordered = sorted(
                cur_children,
                key=lambda c: (-_max_depth(c, children_map, stop_nodes), c),
            )
            primary = ordered[0]
            side_branches = ordered[1:]
            chain_names = [_node_label(nodes, ni) for ni in chain]
            side_inherited = list(inherited_skirt_kw)
            if inherit_container_kw:
                for kw in _find_matching_keywords(skirt_keywords, chain_names):
                    if kw not in side_inherited:
                        side_inherited.append(kw)
            for sb in side_branches:
                _decompose_subtree_under_hips(
                    sb,
                    nodes=nodes,
                    children_map=children_map,
                    stop_nodes=stop_nodes,
                    skirt_keywords=skirt_keywords,
                    inherit_container_kw=inherit_container_kw,
                    inherited_skirt_kw=side_inherited,
                    chains_out=chains_out,
                    containers_out=containers_out,
                )
            chain.append(primary)
            cur = primary

    chains_out.append((chain, list(inherited_skirt_kw), None))


def _scan_unexpected_anchor_skirt_chains(
    *,
    hips_node: int,
    nodes: Sequence[Mapping[str, Any]],
    children_map: Mapping[int, Sequence[int]],
    node_to_bone: Mapping[int, str],
    world_matrices: Sequence[list[float]],
    bone_world_verts: Mapping[int, Sequence[tuple[tuple[float, float, float], float]]],
    det_cfg: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Find skirt-named chains anchored under non-hips humanoid bones (needs_confirmation)."""
    non_hips_body = {ni for ni in node_to_bone if ni != hips_node}
    skirt_kws = det_cfg["skirt_keywords"]
    non_skirt_kws = det_cfg["non_skirt_keywords"]
    helper_kws = det_cfg["helper_keywords"]
    hips_pos = _mat4_transform_point(world_matrices[hips_node], (0.0, 0.0, 0.0))

    flagged: list[dict[str, Any]] = []
    for body_node in sorted(non_hips_body):
        body_bone = node_to_bone[body_node]
        for ch in children_map.get(body_node, ()):
            if ch in node_to_bone:
                continue
            chains_sub: list[tuple[list[int], list[str], int | None]] = []
            dummy_containers: list[dict[str, Any]] = []
            _decompose_subtree_under_hips(
                ch,
                nodes=nodes,
                children_map=children_map,
                stop_nodes=set(node_to_bone.keys()),
                skirt_keywords=skirt_kws,
                inherit_container_kw=bool(det_cfg["inherit_container_skirt_keywords"]),
                inherited_skirt_kw=[],
                chains_out=chains_sub,
                containers_out=dummy_containers,
            )
            for chain_nodes, inh_kw, _ in chains_sub:
                names = [_node_label(nodes, ni) for ni in chain_nodes]
                direct_skirt = _find_matching_keywords(skirt_kws, names)
                matched_skirt = list(dict.fromkeys(direct_skirt + inh_kw))
                if not matched_skirt:
                    continue
                matched_non = _find_matching_keywords(non_skirt_kws, names)
                matched_help = _find_matching_keywords(helper_kws, names)
                positions = [
                    _mat4_transform_point(world_matrices[ni], (0.0, 0.0, 0.0))
                    for ni in chain_nodes
                ]
                seg_len = sum(
                    _vec3_dist(positions[i], positions[i + 1])
                    for i in range(len(positions) - 1)
                )
                down_ratio = (
                    (positions[0][1] - positions[-1][1]) / seg_len if seg_len > _VECTOR_EPS else 0.0
                )
                root_rad = math.hypot(
                    positions[0][0] - hips_pos[0], positions[0][2] - hips_pos[2]
                )
                v_count = sum(len(bone_world_verts.get(ni, ())) for ni in chain_nodes)
                flagged.append(
                    {
                        "chain_id": f"unexpected_anchor_chain_{len(flagged)}",
                        "root_node": chain_nodes[0],
                        "root_name": names[0],
                        "nodes": list(chain_nodes),
                        "node_names": names,
                        "anchor_bone": body_bone,
                        "anchor_node": body_node,
                        "status": "needs_confirmation",
                        "status_label_ja": "要確認",
                        "ambiguity_code": "unexpected_anchor_bone",
                        "matched_skirt_keywords": matched_skirt,
                        "matched_non_skirt_keywords": matched_non,
                        "matched_ambiguous_keywords": [],
                        "matched_helper_keywords": matched_help,
                        "chain_length_m": _round_float(seg_len),
                        "downward_ratio": _round_float(down_ratio),
                        "root_radial_distance_m": _round_float(root_rad),
                        "vertex_count": v_count,
                        "reason": (
                            f"Chain '{names[0]}' matches skirt keywords {matched_skirt} "
                            f"but is anchored under '{body_bone}' instead of 'hips'; "
                            "not auto-fitted (needs confirmation)."
                        ),
                        "basis": {
                            "expected_anchor": "hips",
                            "actual_anchor": body_bone,
                            "joint_count": len(chain_nodes),
                        },
                    }
                )
    return flagged


def _detect_and_classify_skirt_chains(
    *,
    hips_node: int,
    nodes: Sequence[Mapping[str, Any]],
    children_map: Mapping[int, Sequence[int]],
    node_to_bone: Mapping[int, str],
    world_matrices: Sequence[list[float]],
    bone_world_verts: Mapping[int, Sequence[tuple[tuple[float, float, float], float]]],
    det_cfg: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Detect and classify candidate chains under ``hips``."""
    non_hips_body = {ni for ni in node_to_bone if ni != hips_node}
    skirt_kws = det_cfg["skirt_keywords"]
    amb_kws = det_cfg["ambiguous_cloth_keywords"]
    non_skirt_kws = det_cfg["non_skirt_keywords"]
    helper_kws = det_cfg["helper_keywords"]
    inherit_kw = bool(det_cfg["inherit_container_skirt_keywords"])

    min_joints = int(det_cfg["min_chain_joints"])
    max_joints = int(det_cfg["max_chain_joints"])
    min_len = float(det_cfg["min_chain_length_m"])
    conf_down = float(det_cfg["confirmed_downward_ratio_min"])
    amb_down = float(det_cfg["ambiguous_downward_ratio_min"])
    min_rad = float(det_cfg["min_root_radial_distance_m"])
    max_rad = float(det_cfg["max_root_radial_distance_m"])
    amb_rad_max = float(det_cfg["ambiguous_root_radial_max_m"])

    hips_pos = _mat4_transform_point(world_matrices[hips_node], (0.0, 0.0, 0.0))

    raw_chains: list[tuple[list[int], list[str], int | None]] = []
    excluded: list[dict[str, Any]] = []

    for child_idx in children_map.get(hips_node, ()):
        if child_idx in non_hips_body:
            continue
        _decompose_subtree_under_hips(
            child_idx,
            nodes=nodes,
            children_map=children_map,
            stop_nodes=non_hips_body,
            skirt_keywords=skirt_kws,
            inherit_container_kw=inherit_kw,
            inherited_skirt_kw=[],
            chains_out=raw_chains,
            containers_out=excluded,
        )

    confirmed: list[dict[str, Any]] = []
    needs_confirmation: list[dict[str, Any]] = []

    for chain_nodes, inherited_skirt, _ in raw_chains:
        names = [_node_label(nodes, ni) for ni in chain_nodes]
        direct_skirt = _find_matching_keywords(skirt_kws, names)
        matched_skirt = list(dict.fromkeys(direct_skirt + inherited_skirt))
        keyword_source = (
            "chain_node"
            if direct_skirt
            else ("parent_container" if inherited_skirt else "none")
        )
        matched_amb = _find_matching_keywords(amb_kws, names)
        matched_non = _find_matching_keywords(non_skirt_kws, names)
        matched_help = _find_matching_keywords(helper_kws, names)

        positions = [
            _mat4_transform_point(world_matrices[ni], (0.0, 0.0, 0.0))
            for ni in chain_nodes
        ]
        chain_len = sum(
            _vec3_dist(positions[i], positions[i + 1]) for i in range(len(positions) - 1)
        )
        dy_down = positions[0][1] - positions[-1][1]
        down_ratio = dy_down / chain_len if chain_len > _VECTOR_EPS else 0.0
        root_rad = math.hypot(positions[0][0] - hips_pos[0], positions[0][2] - hips_pos[2])
        v_count = sum(len(bone_world_verts.get(ni, ())) for ni in chain_nodes)

        geom_basis = {
            "joint_count": len(chain_nodes),
            "keyword_source": keyword_source,
            "root_world_pos": _round_vec3(positions[0]),
            "tip_world_pos": _round_vec3(positions[-1]),
            "chain_length_m": _round_float(chain_len),
            "downward_ratio": _round_float(down_ratio),
            "root_radial_distance_m": _round_float(root_rad),
            "vertex_count": v_count,
            "thresholds": {
                "min_chain_joints": min_joints,
                "max_chain_joints": max_joints,
                "min_chain_length_m": min_len,
                "confirmed_downward_ratio_min": conf_down,
                "ambiguous_downward_ratio_min": amb_down,
                "min_root_radial_distance_m": min_rad,
                "max_root_radial_distance_m": max_rad,
            },
        }

        def _make_ambiguous(code: str, reason: str) -> dict[str, Any]:
            return {
                "chain_id": f"candidate_chain_{len(needs_confirmation)}",
                "root_node": chain_nodes[0],
                "root_name": names[0],
                "nodes": list(chain_nodes),
                "node_names": names,
                "anchor_bone": "hips",
                "anchor_node": hips_node,
                "status": "needs_confirmation",
                "status_label_ja": "要確認",
                "ambiguity_code": code,
                "matched_skirt_keywords": matched_skirt,
                "matched_non_skirt_keywords": matched_non,
                "matched_ambiguous_keywords": matched_amb,
                "matched_helper_keywords": matched_help,
                "chain_length_m": _round_float(chain_len),
                "downward_ratio": _round_float(down_ratio),
                "root_radial_distance_m": _round_float(root_rad),
                "vertex_count": v_count,
                "reason": reason,
                "basis": geom_basis,
            }

        if matched_skirt and (matched_non or matched_help):
            needs_confirmation.append(
                _make_ambiguous(
                    "conflicting_keywords",
                    (
                        f"Chain '{names[0]}' matches both skirt keywords {matched_skirt} "
                        f"and non-skirt/helper keywords {matched_non + matched_help}; "
                        "not auto-fitted (needs confirmation)."
                    ),
                )
            )
            continue

        if matched_help and not matched_skirt:
            excluded.append(
                {
                    "root_node": chain_nodes[0],
                    "root_name": names[0],
                    "nodes": list(chain_nodes),
                    "node_names": names,
                    "status": "excluded",
                    "status_label_ja": "対象外",
                    "exclusion_code": "helper_or_twist_bone",
                    "reason": (
                        f"Chain '{names[0]}' matches helper/twist keywords {matched_help}."
                    ),
                }
            )
            continue

        if matched_non and not matched_skirt:
            excluded.append(
                {
                    "root_node": chain_nodes[0],
                    "root_name": names[0],
                    "nodes": list(chain_nodes),
                    "node_names": names,
                    "status": "excluded",
                    "status_label_ja": "対象外",
                    "exclusion_code": "non_skirt_keyword",
                    "reason": (
                        f"Chain '{names[0]}' matches non-skirt keywords {matched_non}."
                    ),
                }
            )
            continue

        if matched_skirt:
            if len(chain_nodes) < min_joints:
                needs_confirmation.append(
                    _make_ambiguous(
                        "insufficient_chain_joints",
                        (
                            f"Chain '{names[0]}' matches skirt keywords {matched_skirt} "
                            f"but has only {len(chain_nodes)} joint(s) (< {min_joints}); "
                            "not auto-fitted (needs confirmation)."
                        ),
                    )
                )
                continue
            if len(chain_nodes) > max_joints:
                needs_confirmation.append(
                    _make_ambiguous(
                        "chain_too_long",
                        (
                            f"Chain '{names[0]}' has {len(chain_nodes)} joints (> {max_joints}); "
                            "not auto-fitted (needs confirmation)."
                        ),
                    )
                )
                continue
            if chain_len < min_len:
                needs_confirmation.append(
                    _make_ambiguous(
                        "chain_length_too_short",
                        (
                            f"Chain '{names[0]}' matches skirt keywords {matched_skirt} "
                            f"but physical length {_round_float(chain_len)}m < {min_len}m; "
                            "not auto-fitted (needs confirmation)."
                        ),
                    )
                )
                continue
            if down_ratio < conf_down:
                code = (
                    "borderline_downward_geometry"
                    if down_ratio >= amb_down
                    else "non_downward_geometry"
                )
                needs_confirmation.append(
                    _make_ambiguous(
                        code,
                        (
                            f"Chain '{names[0]}' matches skirt keywords {matched_skirt} "
                            f"but downward_ratio {_round_float(down_ratio)} < {conf_down}; "
                            "not auto-fitted (needs confirmation)."
                        ),
                    )
                )
                continue
            if root_rad < min_rad or root_rad > max_rad:
                needs_confirmation.append(
                    _make_ambiguous(
                        "radial_distance_out_of_range",
                        (
                            f"Chain '{names[0]}' matches skirt keywords {matched_skirt} "
                            f"but root radial distance from hips {_round_float(root_rad)}m "
                            f"is outside [{min_rad}, {max_rad}]m; "
                            "not auto-fitted (needs confirmation)."
                        ),
                    )
                )
                continue

            confirmed.append(
                {
                    "chain_id": f"skirt_chain_{len(confirmed)}",
                    "root_node": chain_nodes[0],
                    "root_name": names[0],
                    "nodes": list(chain_nodes),
                    "node_names": names,
                    "anchor_bone": "hips",
                    "anchor_node": hips_node,
                    "status": "confirmed_skirt",
                    "status_label_ja": "スカート確定",
                    "matched_keywords": matched_skirt,
                    "chain_length_m": _round_float(chain_len),
                    "downward_ratio": _round_float(down_ratio),
                    "root_radial_distance_m": _round_float(root_rad),
                    "vertex_count": v_count,
                    "reason": (
                        f"Confirmed skirt cloth chain under hips via keywords {matched_skirt} "
                        f"({len(chain_nodes)} joints, length {_round_float(chain_len)}m, "
                        f"downward_ratio {_round_float(down_ratio)})."
                    ),
                    "basis": geom_basis,
                }
            )
            continue

        if matched_amb:
            needs_confirmation.append(
                _make_ambiguous(
                    "ambiguous_cloth_keyword",
                    (
                        f"Chain '{names[0]}' under hips matches ambiguous cloth keywords "
                        f"{matched_amb} without an explicit skirt keyword; "
                        "not auto-fitted (needs confirmation)."
                    ),
                )
            )
            continue

        if len(chain_nodes) < min_joints:
            excluded.append(
                {
                    "root_node": chain_nodes[0],
                    "root_name": names[0],
                    "nodes": list(chain_nodes),
                    "node_names": names,
                    "status": "excluded",
                    "status_label_ja": "対象外",
                    "exclusion_code": "single_unlabeled_node",
                    "reason": (
                        f"Unlabeled single node '{names[0]}' under hips (< {min_joints} joints)."
                    ),
                }
            )
            continue

        if chain_len >= min_len and down_ratio >= amb_down and root_rad <= amb_rad_max:
            needs_confirmation.append(
                _make_ambiguous(
                    "unlabeled_hips_downward_chain",
                    (
                        f"Unlabeled chain '{names[0]}' under hips hangs downward "
                        f"(downward_ratio={_round_float(down_ratio)}, "
                        f"length={_round_float(chain_len)}m, "
                        f"radial_offset={_round_float(root_rad)}m) "
                        "without a skirt keyword; not auto-fitted (needs confirmation)."
                    ),
                )
            )
        else:
            excluded.append(
                {
                    "root_node": chain_nodes[0],
                    "root_name": names[0],
                    "nodes": list(chain_nodes),
                    "node_names": names,
                    "status": "excluded",
                    "status_label_ja": "対象外",
                    "exclusion_code": "non_downward_unlabeled",
                    "reason": (
                        f"Unlabeled chain '{names[0]}' under hips does not match skirt "
                        f"drape geometry (downward_ratio={_round_float(down_ratio)}, "
                        f"length={_round_float(chain_len)}m, "
                        f"radial_offset={_round_float(root_rad)}m)."
                    ),
                }
            )

    unexpected_anchor = _scan_unexpected_anchor_skirt_chains(
        hips_node=hips_node,
        nodes=nodes,
        children_map=children_map,
        node_to_bone=node_to_bone,
        world_matrices=world_matrices,
        bone_world_verts=bone_world_verts,
        det_cfg=det_cfg,
    )
    needs_confirmation.extend(unexpected_anchor)

    return confirmed, needs_confirmation, excluded

# ---------------------------------------------------------------------------
# Existing collider inspection (non-destructive)
# ---------------------------------------------------------------------------


def _inspect_existing_colliders(
    gltf: Mapping[str, Any],
    nodes: Sequence[Mapping[str, Any]],
    world_matrices: Sequence[list[float]],
) -> tuple[
    list[dict[str, Any]],
    dict[int, list[dict[str, Any]]],
    list[dict[str, Any]],
    dict[int, list[float]],
]:
    """Inspect existing VRMC_springBone colliders and VRM 0.x colliderGroups without mutating."""
    n_count = len(nodes)
    exts = gltf.get("extensions") if isinstance(gltf.get("extensions"), Mapping) else {}
    sb = exts.get(SPRING_BONE_EXTENSION_NAME) if isinstance(exts, Mapping) else None
    sb_map = sb if isinstance(sb, Mapping) else {}

    raw_colliders = sb_map.get("colliders") if isinstance(sb_map.get("colliders"), list) else []
    raw_groups = (
        sb_map.get("colliderGroups") if isinstance(sb_map.get("colliderGroups"), list) else []
    )

    auto_skirt_group_names = set(_SKIRT_GROUP_NAMES.values())
    auto_skirt_indices: set[int] = set()
    for g_obj in raw_groups:
        if (
            isinstance(g_obj, Mapping)
            and str(g_obj.get("name", "")) in auto_skirt_group_names
            and isinstance(g_obj.get("colliders"), list)
        ):
            for ci in g_obj["colliders"]:
                if _is_int(ci):
                    auto_skirt_indices.add(int(ci))

    preserved_records: list[dict[str, Any]] = []
    by_node: dict[int, list[dict[str, Any]]] = {}

    for c_idx, c_obj in enumerate(raw_colliders):
        if not isinstance(c_obj, Mapping):
            continue
        c_node = c_obj.get("node")
        node_i = int(c_node) if _is_int(c_node) and 0 <= int(c_node) < n_count else None
        preserved_records.append(
            {
                "collider_index": c_idx,
                "node": node_i,
                "node_name": _node_label(nodes, node_i) if node_i is not None else None,
                "status": "existing",
                "status_label_ja": "既存あり",
                "collider": copy.deepcopy(dict(c_obj)),
            }
        )
        if node_i is None:
            continue
        shape = c_obj.get("shape")
        if not isinstance(shape, Mapping):
            continue
        w_m = world_matrices[node_i]
        scale = _mat4_avg_scale(w_m)
        if isinstance(shape.get("sphere"), Mapping):
            sp = shape["sphere"]
            off = sp.get("offset", [0.0, 0.0, 0.0])
            rad = sp.get("radius", 0.0)
            if (
                isinstance(off, list)
                and len(off) == 3
                and all(_is_number(v) for v in off)
                and _is_number(rad)
            ):
                by_node.setdefault(node_i, []).append(
                    {
                        "collider_index": c_idx,
                        "shape_type": "sphere",
                        "offset_world": _mat4_transform_point(w_m, off),
                        "tail_world": None,
                        "radius_world": float(rad) * scale,
                        "is_auto_skirt": c_idx in auto_skirt_indices,
                    }
                )
        elif isinstance(shape.get("capsule"), Mapping):
            cp = shape["capsule"]
            off = cp.get("offset", [0.0, 0.0, 0.0])
            tail = cp.get("tail", [0.0, 0.0, 0.0])
            rad = cp.get("radius", 0.0)
            if (
                isinstance(off, list)
                and len(off) == 3
                and all(_is_number(v) for v in off)
                and isinstance(tail, list)
                and len(tail) == 3
                and all(_is_number(v) for v in tail)
                and _is_number(rad)
            ):
                by_node.setdefault(node_i, []).append(
                    {
                        "collider_index": c_idx,
                        "shape_type": "capsule",
                        "offset_world": _mat4_transform_point(w_m, off),
                        "tail_world": _mat4_transform_point(w_m, tail),
                        "radius_world": float(rad) * scale,
                        "is_auto_skirt": c_idx in auto_skirt_indices,
                    }
                )

    preserved_groups: list[dict[str, Any]] = []
    for g_idx, g_obj in enumerate(raw_groups):
        if not isinstance(g_obj, Mapping):
            continue
        preserved_groups.append(
            {
                "group_index": g_idx,
                "name": str(g_obj.get("name", f"colliderGroup_{g_idx}")),
                "colliders": (
                    list(g_obj["colliders"]) if isinstance(g_obj.get("colliders"), list) else []
                ),
                "status": "existing",
                "status_label_ja": "既存あり",
            }
        )

    vrm0_radii_by_node: dict[int, list[float]] = {}
    vrm0 = exts.get("VRM") if isinstance(exts, Mapping) else None
    if isinstance(vrm0, Mapping):
        sec0 = vrm0.get("secondaryAnimation")
        if isinstance(sec0, Mapping) and isinstance(sec0.get("colliderGroups"), list):
            for cg in sec0["colliderGroups"]:
                if not isinstance(cg, Mapping) or not _is_int(cg.get("node")):
                    continue
                ni = int(cg["node"])
                if not (0 <= ni < n_count):
                    continue
                scale = _mat4_avg_scale(world_matrices[ni])
                cols = cg.get("colliders")
                if not isinstance(cols, list):
                    continue
                for col in cols:
                    if isinstance(col, Mapping) and _is_number(col.get("radius")):
                        vrm0_radii_by_node.setdefault(ni, []).append(float(col["radius"]) * scale)

    return preserved_records, by_node, preserved_groups, vrm0_radii_by_node


def _find_coincident_existing_colliders(
    existing_on_node: Sequence[Mapping[str, Any]],
    *,
    shape_type: str,
    offset_world: tuple[float, float, float],
    tail_world: tuple[float, float, float] | None,
    radius_world: float,
    match_dist_m: float,
    match_rad_tol_m: float,
) -> list[int]:
    """Return existing collider indices that already cover the target collider geometry."""
    matched: list[int] = []
    for ex in existing_on_node:
        if ex["shape_type"] != shape_type:
            continue
        ex_rad = float(ex["radius_world"])
        if ex_rad + match_rad_tol_m < radius_world:
            continue
        if shape_type == "sphere":
            if _vec3_dist(ex["offset_world"], offset_world) <= match_dist_m:
                matched.append(int(ex["collider_index"]))
        elif shape_type == "capsule" and tail_world is not None and ex["tail_world"] is not None:
            d_direct = max(
                _vec3_dist(ex["offset_world"], offset_world),
                _vec3_dist(ex["tail_world"], tail_world),
            )
            d_rev = max(
                _vec3_dist(ex["offset_world"], tail_world),
                _vec3_dist(ex["tail_world"], offset_world),
            )
            if min(d_direct, d_rev) <= match_dist_m:
                matched.append(int(ex["collider_index"]))
    return matched


# ---------------------------------------------------------------------------
# Skirt envelope estimation & leg-interference collider placement
# ---------------------------------------------------------------------------


def _compute_skirt_envelope(
    *,
    confirmed_chains: Sequence[Mapping[str, Any]],
    hips_node: int,
    world_matrices: Sequence[list[float]],
    bone_world_verts: Mapping[int, Sequence[tuple[tuple[float, float, float], float]]],
    ve_cfg: Mapping[str, Any],
) -> tuple[dict[str, Any], list[tuple[float, float, float]]]:
    """Compute world-space skirt vertical span and radial envelope around ``hips``."""
    hips_pos = _mat4_transform_point(world_matrices[hips_node], (0.0, 0.0, 0.0))
    skirt_nodes: set[int] = set()
    for ch in confirmed_chains:
        for ni in ch["nodes"]:
            skirt_nodes.add(int(ni))

    skirt_pts: list[tuple[float, float, float]] = []
    for ni in sorted(skirt_nodes):
        for pt, _wt in bone_world_verts.get(ni, ()):
            skirt_pts.append(pt)

    min_verts = int(ve_cfg["min_vertex_count"])
    if len(skirt_pts) >= min_verts:
        method = "vertex_envelope"
        sample_pts = skirt_pts
    else:
        method = "bone_chain_fallback"
        sample_pts = [
            _mat4_transform_point(world_matrices[ni], (0.0, 0.0, 0.0))
            for ni in sorted(skirt_nodes)
        ]

    ys = [p[1] for p in sample_pts]
    radii_hips = [math.hypot(p[0] - hips_pos[0], p[2] - hips_pos[2]) for p in sample_pts]

    y_top = _percentile(ys, float(ve_cfg["skirt_top_y_percentile"]))
    y_bottom = _percentile(ys, float(ve_cfg["skirt_bottom_y_percentile"]))
    if y_bottom > y_top:
        y_bottom, y_top = y_top, y_bottom

    r_inner = _percentile(radii_hips, float(ve_cfg["skirt_inner_radius_percentile"]))
    r_outer = _percentile(radii_hips, float(ve_cfg["skirt_outer_radius_percentile"]))

    envelope = {
        "available": True,
        "estimation_method": method,
        "confirmed_chain_count": len(confirmed_chains),
        "skirt_node_count": len(skirt_nodes),
        "skirt_vertex_count": len(skirt_pts),
        "sample_point_count": len(sample_pts),
        "world_y_top": _round_float(y_top),
        "world_y_bottom": _round_float(y_bottom),
        "vertical_span_m": _round_float(y_top - y_bottom),
        "hips_inner_radius_m": _round_float(r_inner),
        "hips_outer_radius_m": _round_float(r_outer),
        "basis": {
            "skirt_top_y_percentile": float(ve_cfg["skirt_top_y_percentile"]),
            "skirt_bottom_y_percentile": float(ve_cfg["skirt_bottom_y_percentile"]),
            "skirt_inner_radius_percentile": float(ve_cfg["skirt_inner_radius_percentile"]),
            "skirt_outer_radius_percentile": float(ve_cfg["skirt_outer_radius_percentile"]),
        },
    }
    return envelope, sample_pts


def _estimate_bone_vertex_radius_along_segment(
    bone_verts_world: Sequence[tuple[tuple[float, float, float], float]],
    seg_a: tuple[float, float, float],
    seg_b: tuple[float, float, float],
    *,
    axial_min: float,
    axial_max: float,
    percentile_q: float,
    min_vertex_count: int,
) -> tuple[float | None, int]:
    """Estimate radial thickness of a body segment from world-space vertices."""
    ab = _vec3_sub(seg_b, seg_a)
    ab_len_sq = _vec3_dot(ab, ab)
    if ab_len_sq <= _VECTOR_EPS:
        return None, 0
    dists: list[float] = []
    for pt, _wt in bone_verts_world:
        t = _vec3_dot(_vec3_sub(pt, seg_a), ab) / ab_len_sq
        if axial_min <= t <= axial_max:
            proj = _vec3_add(seg_a, _vec3_scale(ab, max(0.0, min(1.0, t))))
            dists.append(_vec3_dist(pt, proj))
    if len(dists) < min_vertex_count:
        return None, len(dists)
    return _percentile(dists, percentile_q), len(dists)


def _estimate_hips_body_radius(
    hips_verts_world: Sequence[tuple[tuple[float, float, float], float]],
    hips_pos: tuple[float, float, float],
    *,
    percentile_q: float,
    min_vertex_count: int,
) -> tuple[float | None, int]:
    if len(hips_verts_world) < min_vertex_count:
        return None, len(hips_verts_world)
    dists = [_vec3_dist(pt, hips_pos) for pt, _wt in hips_verts_world]
    return _percentile(dists, percentile_q), len(dists)


def _compute_vertical_overlap_t(
    seg_a: tuple[float, float, float],
    seg_b: tuple[float, float, float],
    y_low: float,
    y_high: float,
) -> tuple[float, float, float]:
    """Compute parameter interval ``[t_start, t_end]`` along ``seg_a -> seg_b`` overlapping ``[y_low, y_high]``."""
    ay, by = seg_a[1], seg_b[1]
    dy = by - ay
    if abs(dy) <= _VECTOR_EPS:
        if y_low <= ay <= y_high:
            return 0.0, 1.0, 1.0
        return 0.0, 0.0, 0.0

    t1 = (y_low - ay) / dy
    t2 = (y_high - ay) / dy
    lo = max(0.0, min(t1, t2))
    hi = min(1.0, max(t1, t2))
    if hi <= lo:
        return 0.0, 0.0, 0.0
    return lo, hi, hi - lo


def _clamp_radius(value: float, min_r: float, max_r: float) -> tuple[float, bool]:
    if value < min_r:
        return min_r, True
    if value > max_r:
        return max_r, True
    return value, False


def _ensure_extension_used(gltf: dict[str, Any], ext_name: str) -> None:
    used = gltf.get("extensionsUsed")
    if not isinstance(used, list):
        gltf["extensionsUsed"] = [ext_name]
    elif ext_name not in used:
        used.append(ext_name)

def _generate_hips_skirt_collider(
    *,
    hips_node: int,
    bone_to_node: Mapping[str, int],
    nodes: Sequence[Mapping[str, Any]],
    world_matrices: Sequence[list[float]],
    bone_world_verts: Mapping[int, Sequence[tuple[tuple[float, float, float], float]]],
    skirt_envelope: Mapping[str, Any],
    ve_cfg: Mapping[str, Any],
    col_cfg: Mapping[str, Any],
    existing_v1_by_node: Mapping[int, Sequence[Mapping[str, Any]]],
    vrm0_radii_by_node: Mapping[int, Sequence[float]],
    to_local: Any,
    base_collider_count: int,
    new_colliders: list[dict[str, Any]],
    region_new_indices: dict[str, list[int]],
    warnings: list[str],
) -> tuple[list[dict[str, Any]], int, int]:
    """Generate hips pelvic-bridge (or hips inner-core fallback) skirt collider."""
    items: list[dict[str, Any]] = []
    count_generated = 0
    count_existing = 0

    y_top = float(skirt_envelope["world_y_top"])
    y_bot = float(skirt_envelope["world_y_bottom"])
    hips_inner_r = float(skirt_envelope["hips_inner_radius_m"])
    min_seg_len = float(col_cfg["min_segment_length_m"])
    cloth_inset = float(col_cfg["skirt_cloth_inset_m"])
    tight_max_extra = float(col_cfg["tight_skirt_max_extra_m"])
    match_dist = float(col_cfg["existing_match_distance_m"])
    match_rad_tol = float(col_cfg["existing_match_radius_tolerance_m"])
    min_v_count = int(ve_cfg["min_vertex_count"])
    axial_min = float(ve_cfg["axial_min_ratio"])
    axial_max = float(ve_cfg["axial_max_ratio"])
    leg_body_pct = float(ve_cfg["leg_body_radius_percentile"])
    hips_body_pct = float(ve_cfg["hips_body_radius_percentile"])

    hips_pos = _mat4_transform_point(world_matrices[hips_node], (0.0, 0.0, 0.0))
    hips_scale = _mat4_avg_scale(world_matrices[hips_node])
    l_up = bone_to_node.get("leftUpperLeg")
    r_up = bone_to_node.get("rightUpperLeg")
    has_upper_legs = l_up is not None or r_up is not None

    upper_leg_base_radii: list[float] = []
    for up_bone, low_bone in (("leftUpperLeg", "leftLowerLeg"), ("rightUpperLeg", "rightLowerLeg")):
        u_ni = bone_to_node.get(up_bone)
        l_ni = bone_to_node.get(low_bone)
        if u_ni is None:
            continue
        ex_rads = [float(e["radius_world"]) for e in existing_v1_by_node.get(u_ni, ()) if not e.get("is_auto_skirt")]
        ex_rads.extend(vrm0_radii_by_node.get(u_ni, ()))
        v_rad = None
        if l_ni is not None:
            u_pos = _mat4_transform_point(world_matrices[u_ni], (0.0, 0.0, 0.0))
            l_pos = _mat4_transform_point(world_matrices[l_ni], (0.0, 0.0, 0.0))
            v_rad, _ = _estimate_bone_vertex_radius_along_segment(
                bone_world_verts.get(u_ni, ()),
                u_pos,
                l_pos,
                axial_min=axial_min,
                axial_max=axial_max,
                percentile_q=leg_body_pct,
                min_vertex_count=min_v_count,
            )
        cands = [r for r in ([v_rad] + ex_rads) if r is not None and r > 0.0]
        if cands:
            upper_leg_base_radii.append(max(cands))

    if has_upper_legs:
        hb_cfg = col_cfg["hips_bridge"]
        if not bool(hb_cfg["enabled"]):
            return items, count_generated, count_existing

        if l_up is not None and r_up is not None:
            lu_pos = _mat4_transform_point(world_matrices[l_up], (0.0, 0.0, 0.0))
            ru_pos = _mat4_transform_point(world_matrices[r_up], (0.0, 0.0, 0.0))
            leg_mid = _vec3_lerp(lu_pos, ru_pos, 0.5)
            half_hip_span = _vec3_dist(lu_pos, ru_pos) * 0.5
        else:
            one_leg = l_up if l_up is not None else r_up
            assert one_leg is not None
            one_pos = _mat4_transform_point(world_matrices[one_leg], (0.0, 0.0, 0.0))
            leg_mid = (hips_pos[0], one_pos[1], hips_pos[2])
            half_hip_span = abs(one_pos[0] - hips_pos[0])

        bridge_ratio = float(hb_cfg["bridge_vertical_ratio"])
        bridge_center_world = (
            leg_mid[0],
            hips_pos[1] + (leg_mid[1] - hips_pos[1]) * bridge_ratio,
            leg_mid[2],
        )
        avg_leg_r = (
            sum(upper_leg_base_radii) / len(upper_leg_base_radii)
            if upper_leg_base_radii
            else 0.0
        )
        span_target_r = half_hip_span + avg_leg_r * float(hb_cfg["bridge_leg_blend_ratio"])

        hips_body_r, hips_v_count = _estimate_hips_body_radius(
            bone_world_verts.get(hips_node, ()),
            hips_pos,
            percentile_q=hips_body_pct,
            min_vertex_count=min_v_count,
        )
        existing_hips_list = existing_v1_by_node.get(hips_node, ())
        existing_hips_rads = [float(e["radius_world"]) for e in existing_hips_list if not e.get("is_auto_skirt")] + list(
            vrm0_radii_by_node.get(hips_node, ())
        )
        existing_hips_max_r = max(existing_hips_rads) if existing_hips_rads else None

        base_candidates = [
            r
            for r in (span_target_r, hips_body_r, existing_hips_max_r)
            if r is not None and r > 0.0
        ]
        if base_candidates:
            base_pelvis_r = max(base_candidates)
            est_method = (
                "vertex_and_leg_bridge"
                if skirt_envelope["estimation_method"] == "vertex_envelope"
                else "bone_chain_and_leg_bridge"
            )
        else:
            base_pelvis_r = float(hb_cfg["fallback_radius_m"])
            est_method = "config_fallback"

        target_from_body = base_pelvis_r * (
            1.0 + float(hb_cfg["interference_margin_ratio"])
        ) + float(hb_cfg["interference_padding_m"])

        skirt_cap = hips_inner_r - cloth_inset if hips_inner_r > cloth_inset else None
        if skirt_cap is not None and skirt_cap > base_pelvis_r:
            unclamped_r = min(target_from_body, skirt_cap)
            clearance_mode = "bounded_by_skirt_inner_envelope"
        elif skirt_cap is not None and skirt_cap <= base_pelvis_r:
            unclamped_r = min(target_from_body, base_pelvis_r + tight_max_extra)
            clearance_mode = "tight_skirt_clearance"
        else:
            unclamped_r = target_from_body
            clearance_mode = "body_margin_only"

        final_r_world, clamped = _clamp_radius(
            unclamped_r, float(hb_cfg["min_radius_m"]), float(hb_cfg["max_radius_m"])
        )
        coincident = _find_coincident_existing_colliders(
            existing_hips_list,
            shape_type="sphere",
            offset_world=bridge_center_world,
            tail_world=None,
            radius_world=final_r_world,
            match_dist_m=match_dist,
            match_rad_tol_m=match_rad_tol,
        )
        interfering_ex = [int(e["collider_index"]) for e in existing_hips_list]
        center_local = to_local(hips_node, bridge_center_world)
        collider_obj = {
            "node": hips_node,
            "shape": {
                "sphere": {
                    "offset": _round_vec3(center_local),
                    "radius": _round_float(final_r_world / hips_scale),
                }
            },
        }
        basis = {
            "estimation_method": est_method,
            "clearance_mode": clearance_mode,
            "hips_vertex_count": hips_v_count,
            "skirt_sample_count": int(skirt_envelope["sample_point_count"]),
            "half_hip_span_m": _round_float(half_hip_span),
            "avg_upper_leg_radius_m": _round_float(avg_leg_r),
            "hips_body_radius_m": _round_float(hips_body_r) if hips_body_r is not None else None,
            "existing_hips_collider_radius_m": (
                _round_float(existing_hips_max_r) if existing_hips_max_r is not None else None
            ),
            "skirt_hips_inner_radius_m": _round_float(hips_inner_r),
            "interference_margin_ratio": float(hb_cfg["interference_margin_ratio"]),
            "interference_padding_m": float(hb_cfg["interference_padding_m"]),
            "unclamped_radius_m": _round_float(unclamped_r),
            "final_radius_m": _round_float(final_r_world),
            "clamped": clamped,
            "min_radius_m": float(hb_cfg["min_radius_m"]),
            "max_radius_m": float(hb_cfg["max_radius_m"]),
            "node_scale": _round_float(hips_scale),
        }
        if coincident:
            count_existing += 1
            items.append(
                {
                    "slot": "skirt_hips_bridge",
                    "region": "hips",
                    "node": hips_node,
                    "node_name": _node_label(nodes, hips_node),
                    "bone": "hips",
                    "end_node": None,
                    "end_bone": None,
                    "shape_type": "sphere",
                    "status": "existing",
                    "status_label_ja": "既存あり",
                    "collider_index": coincident[0],
                    "existing_collider_indices": coincident,
                    "interfering_existing_collider_indices": interfering_ex,
                    "collider": None,
                    "reason": (
                        f"Existing collider(s) {coincident} on hips already cover the "
                        "pelvic skirt-bridge guard; preserved without overwriting."
                    ),
                    "basis": basis,
                }
            )
        else:
            new_idx = base_collider_count + len(new_colliders)
            new_colliders.append(collider_obj)
            region_new_indices.setdefault("hips", []).append(new_idx)
            count_generated += 1
            items.append(
                {
                    "slot": "skirt_hips_bridge",
                    "region": "hips",
                    "node": hips_node,
                    "node_name": _node_label(nodes, hips_node),
                    "bone": "hips",
                    "end_node": None,
                    "end_bone": None,
                    "shape_type": "sphere",
                    "status": "generated",
                    "status_label_ja": "自動生成",
                    "collider_index": new_idx,
                    "existing_collider_indices": [],
                    "interfering_existing_collider_indices": interfering_ex,
                    "collider": copy.deepcopy(collider_obj),
                    "reason": (
                        f"Generated pelvic hip-bridge skirt guard sphere on hips "
                        f"(radius={_round_float(final_r_world)}m, {clearance_mode})."
                    ),
                    "basis": basis,
                }
            )
        return items, count_generated, count_existing

    warnings.append(
        "No humanoid upper-leg bones were resolved; using hips inner-core fallback collider."
    )
    hc_cfg = col_cfg["hips_core_fallback"]
    if not bool(hc_cfg["enabled"]):
        return items, count_generated, count_existing

    if hips_inner_r > _VECTOR_EPS:
        unclamped_r = hips_inner_r * (1.0 - float(hc_cfg["radius_inset_ratio"])) - cloth_inset
        est_method = (
            "vertex_envelope_core"
            if skirt_envelope["estimation_method"] == "vertex_envelope"
            else "bone_chain_core"
        )
    else:
        unclamped_r = float(hc_cfg["fallback_radius_m"])
        est_method = "config_fallback"

    final_r_world, clamped = _clamp_radius(
        unclamped_r, float(hc_cfg["min_radius_m"]), float(hc_cfg["max_radius_m"])
    )
    span = y_top - y_bot
    existing_hips_list = existing_v1_by_node.get(hips_node, ())
    interfering_ex = [int(e["collider_index"]) for e in existing_hips_list]

    if span >= min_seg_len:
        shape_type = "capsule"
        off_w = (hips_pos[0], min(hips_pos[1], y_top), hips_pos[2])
        tail_w = (hips_pos[0], y_bot, hips_pos[2])
        if _vec3_dist(off_w, tail_w) < min_seg_len:
            off_w = (hips_pos[0], y_top, hips_pos[2])
        coincident = _find_coincident_existing_colliders(
            existing_hips_list,
            shape_type="capsule",
            offset_world=off_w,
            tail_world=tail_w,
            radius_world=final_r_world,
            match_dist_m=match_dist,
            match_rad_tol_m=match_rad_tol,
        )
        collider_obj = {
            "node": hips_node,
            "shape": {
                "capsule": {
                    "offset": _round_vec3(to_local(hips_node, off_w)),
                    "tail": _round_vec3(to_local(hips_node, tail_w)),
                    "radius": _round_float(final_r_world / hips_scale),
                }
            },
        }
    else:
        shape_type = "sphere"
        off_w = (hips_pos[0], (y_top + y_bot) * 0.5, hips_pos[2])
        coincident = _find_coincident_existing_colliders(
            existing_hips_list,
            shape_type="sphere",
            offset_world=off_w,
            tail_world=None,
            radius_world=final_r_world,
            match_dist_m=match_dist,
            match_rad_tol_m=match_rad_tol,
        )
        collider_obj = {
            "node": hips_node,
            "shape": {
                "sphere": {
                    "offset": _round_vec3(to_local(hips_node, off_w)),
                    "radius": _round_float(final_r_world / hips_scale),
                }
            },
        }

    basis = {
        "estimation_method": est_method,
        "skirt_hips_inner_radius_m": _round_float(hips_inner_r),
        "radius_inset_ratio": float(hc_cfg["radius_inset_ratio"]),
        "unclamped_radius_m": _round_float(unclamped_r),
        "final_radius_m": _round_float(final_r_world),
        "clamped": clamped,
        "min_radius_m": float(hc_cfg["min_radius_m"]),
        "max_radius_m": float(hc_cfg["max_radius_m"]),
        "node_scale": _round_float(hips_scale),
    }
    if coincident:
        count_existing += 1
        items.append(
            {
                "slot": "skirt_hips_core",
                "region": "hips",
                "node": hips_node,
                "node_name": _node_label(nodes, hips_node),
                "bone": "hips",
                "end_node": None,
                "end_bone": None,
                "shape_type": shape_type,
                "status": "existing",
                "status_label_ja": "既存あり",
                "collider_index": coincident[0],
                "existing_collider_indices": coincident,
                "interfering_existing_collider_indices": interfering_ex,
                "collider": None,
                "reason": (
                    f"Existing collider(s) {coincident} on hips already cover the "
                    "hips inner-core skirt guard; preserved without overwriting."
                ),
                "basis": basis,
            }
        )
    else:
        new_idx = base_collider_count + len(new_colliders)
        new_colliders.append(collider_obj)
        region_new_indices.setdefault("hips", []).append(new_idx)
        count_generated += 1
        items.append(
            {
                "slot": "skirt_hips_core",
                "region": "hips",
                "node": hips_node,
                "node_name": _node_label(nodes, hips_node),
                "bone": "hips",
                "end_node": None,
                "end_bone": None,
                "shape_type": shape_type,
                "status": "generated",
                "status_label_ja": "自動生成",
                "collider_index": new_idx,
                "existing_collider_indices": [],
                "interfering_existing_collider_indices": interfering_ex,
                "collider": copy.deepcopy(collider_obj),
                "reason": (
                    f"Generated fallback hips inner-core skirt guard {shape_type} "
                    f"(radius={_round_float(final_r_world)}m)."
                ),
                "basis": basis,
            }
        )
    return items, count_generated, count_existing

def _generate_leg_skirt_colliders(
    *,
    hips_node: int,
    bone_to_node: Mapping[str, int],
    nodes: Sequence[Mapping[str, Any]],
    world_matrices: Sequence[list[float]],
    bone_world_verts: Mapping[int, Sequence[tuple[tuple[float, float, float], float]]],
    skirt_envelope: Mapping[str, Any],
    skirt_sample_pts: Sequence[tuple[float, float, float]],
    ve_cfg: Mapping[str, Any],
    col_cfg: Mapping[str, Any],
    existing_v1_by_node: Mapping[int, Sequence[Mapping[str, Any]]],
    vrm0_radii_by_node: Mapping[int, Sequence[float]],
    to_local: Any,
    base_collider_count: int,
    new_colliders: list[dict[str, Any]],
    region_new_indices: dict[str, list[int]],
) -> tuple[list[dict[str, Any]], int, int, int]:
    """Generate upper-leg and lower-leg skirt-interference guard capsules."""
    items: list[dict[str, Any]] = []
    count_generated = 0
    count_existing = 0
    count_skipped = 0

    y_top = float(skirt_envelope["world_y_top"])
    y_bot = float(skirt_envelope["world_y_bottom"])
    overlap_margin_y = float(col_cfg["overlap_vertical_margin_m"])
    min_seg_len = float(col_cfg["min_segment_length_m"])
    cloth_inset = float(col_cfg["skirt_cloth_inset_m"])
    tight_max_extra = float(col_cfg["tight_skirt_max_extra_m"])
    match_dist = float(col_cfg["existing_match_distance_m"])
    match_rad_tol = float(col_cfg["existing_match_radius_tolerance_m"])
    min_v_count = int(ve_cfg["min_vertex_count"])
    axial_min = float(ve_cfg["axial_min_ratio"])
    axial_max = float(ve_cfg["axial_max_ratio"])
    leg_body_pct = float(ve_cfg["leg_body_radius_percentile"])
    skirt_clr_pct = float(ve_cfg["skirt_leg_clearance_percentile"])
    hips_pos = _mat4_transform_point(world_matrices[hips_node], (0.0, 0.0, 0.0))

    leg_slots = (
        ("skirt_left_upper_leg", "left_leg", "upper_leg", "leftUpperLeg", "leftLowerLeg"),
        ("skirt_right_upper_leg", "right_leg", "upper_leg", "rightUpperLeg", "rightLowerLeg"),
        ("skirt_left_lower_leg", "left_leg", "lower_leg", "leftLowerLeg", "leftFoot"),
        ("skirt_right_lower_leg", "right_leg", "lower_leg", "rightLowerLeg", "rightFoot"),
    )

    for slot_name, region, part_key, start_bone, end_bone in leg_slots:
        part_cfg = col_cfg[part_key]
        if not bool(part_cfg["enabled"]):
            continue

        start_node = bone_to_node.get(start_bone)
        end_node = bone_to_node.get(end_bone)
        if start_node is None or end_node is None:
            count_skipped += 1
            items.append(
                {
                    "slot": slot_name,
                    "region": region,
                    "node": start_node,
                    "node_name": _node_label(nodes, start_node) if start_node is not None else None,
                    "bone": start_bone,
                    "end_node": end_node,
                    "end_bone": end_bone,
                    "shape_type": "capsule",
                    "status": "skipped",
                    "status_label_ja": "スキップ",
                    "collider_index": None,
                    "existing_collider_indices": [],
                    "interfering_existing_collider_indices": [],
                    "collider": None,
                    "reason": f"Missing bone(s) for segment {start_bone} -> {end_bone}.",
                    "basis": {"skip_code": "missing_leg_bone"},
                }
            )
            continue

        seg_a = _mat4_transform_point(world_matrices[start_node], (0.0, 0.0, 0.0))
        seg_b = _mat4_transform_point(world_matrices[end_node], (0.0, 0.0, 0.0))
        seg_len = _vec3_dist(seg_a, seg_b)
        if seg_len < min_seg_len:
            count_skipped += 1
            items.append(
                {
                    "slot": slot_name,
                    "region": region,
                    "node": start_node,
                    "node_name": _node_label(nodes, start_node),
                    "bone": start_bone,
                    "end_node": end_node,
                    "end_bone": end_bone,
                    "shape_type": "capsule",
                    "status": "skipped",
                    "status_label_ja": "スキップ",
                    "collider_index": None,
                    "existing_collider_indices": [],
                    "interfering_existing_collider_indices": [],
                    "collider": None,
                    "reason": (
                        f"Leg segment {start_bone} -> {end_bone} length "
                        f"{_round_float(seg_len)}m < {min_seg_len}m."
                    ),
                    "basis": {
                        "skip_code": "segment_too_short",
                        "segment_length_m": _round_float(seg_len),
                    },
                }
            )
            continue

        t0, t1, overlap_ratio = _compute_vertical_overlap_t(
            seg_a,
            seg_b,
            y_bot - overlap_margin_y,
            y_top + overlap_margin_y,
        )
        overlap_len = overlap_ratio * seg_len
        min_ov = float(part_cfg["min_overlap_ratio"])
        if overlap_ratio < min_ov or overlap_len < min_seg_len:
            count_skipped += 1
            items.append(
                {
                    "slot": slot_name,
                    "region": region,
                    "node": start_node,
                    "node_name": _node_label(nodes, start_node),
                    "bone": start_bone,
                    "end_node": end_node,
                    "end_bone": end_bone,
                    "shape_type": "capsule",
                    "status": "skipped",
                    "status_label_ja": "スキップ",
                    "collider_index": None,
                    "existing_collider_indices": [],
                    "interfering_existing_collider_indices": [],
                    "collider": None,
                    "reason": (
                        f"Skirt vertical span [{_round_float(y_bot)}, {_round_float(y_top)}]m "
                        f"does not sufficiently overlap {start_bone} -> {end_bone} "
                        f"(overlap_ratio={_round_float(overlap_ratio)} < {min_ov})."
                    ),
                    "basis": {
                        "skip_code": "out_of_skirt_reach",
                        "overlap_ratio": _round_float(overlap_ratio),
                        "overlap_length_m": _round_float(overlap_len),
                        "min_overlap_ratio": min_ov,
                    },
                }
            )
            continue

        pad_t = float(part_cfg["axial_pad_ratio"])
        cap_t0 = max(0.0, t0 - pad_t)
        cap_t1 = min(1.0, t1 + pad_t)
        off_world = _vec3_lerp(seg_a, seg_b, cap_t0)
        tail_world = _vec3_lerp(seg_a, seg_b, cap_t1)

        existing_leg_list = existing_v1_by_node.get(start_node, ())
        interfering_ex = [int(e["collider_index"]) for e in existing_leg_list]
        existing_rads = [float(e["radius_world"]) for e in existing_leg_list if not e.get("is_auto_skirt")] + list(
            vrm0_radii_by_node.get(start_node, ())
        )
        existing_leg_r = max(existing_rads) if existing_rads else None

        leg_vert_r, leg_v_count = _estimate_bone_vertex_radius_along_segment(
            bone_world_verts.get(start_node, ()),
            seg_a,
            seg_b,
            axial_min=axial_min,
            axial_max=axial_max,
            percentile_q=leg_body_pct,
            min_vertex_count=min_v_count,
        )
        if leg_vert_r is not None:
            base_leg_r = leg_vert_r
            leg_est_src = "leg_vertices"
        elif existing_leg_r is not None:
            base_leg_r = existing_leg_r
            leg_est_src = "existing_leg_collider"
        else:
            base_leg_r = seg_len * float(part_cfg["fallback_radius_length_ratio"])
            leg_est_src = "length_fallback"

        effective_leg_r = (
            max(base_leg_r, existing_leg_r) if existing_leg_r is not None else base_leg_r
        )

        band_y_lo = min(off_world[1], tail_world[1]) - overlap_margin_y
        band_y_hi = max(off_world[1], tail_world[1]) + overlap_margin_y
        leg_mid_x = 0.5 * (seg_a[0] + seg_b[0]) - hips_pos[0]
        side_sign = -1.0 if leg_mid_x < -1e-4 else (1.0 if leg_mid_x > 1e-4 else 0.0)

        side_dists: list[float] = []
        all_band_dists: list[float] = []
        for sp in skirt_sample_pts:
            if not (band_y_lo <= sp[1] <= band_y_hi):
                continue
            d_seg, _t_seg = _point_to_segment_distance_and_t(sp, off_world, tail_world)
            all_band_dists.append(d_seg)
            if side_sign == 0.0 or (sp[0] - hips_pos[0]) * side_sign >= -0.02:
                side_dists.append(d_seg)

        if len(side_dists) >= min_v_count:
            skirt_clearance_r = _percentile(side_dists, skirt_clr_pct)
            clearance_src = (
                "side_skirt_vertices"
                if skirt_envelope["estimation_method"] == "vertex_envelope"
                else "side_skirt_bones"
            )
            skirt_band_count = len(side_dists)
        elif len(all_band_dists) >= 1:
            skirt_clearance_r = _percentile(all_band_dists, skirt_clr_pct)
            clearance_src = (
                "all_band_skirt_vertices"
                if skirt_envelope["estimation_method"] == "vertex_envelope"
                else "all_band_skirt_bones"
            )
            skirt_band_count = len(all_band_dists)
        else:
            skirt_clearance_r = None
            clearance_src = "none"
            skirt_band_count = 0

        target_from_leg = effective_leg_r * (
            1.0 + float(part_cfg["interference_margin_ratio"])
        ) + float(part_cfg["interference_padding_m"])

        if skirt_clearance_r is not None:
            max_non_penetrating = skirt_clearance_r - cloth_inset
            if max_non_penetrating > effective_leg_r:
                unclamped_r = min(target_from_leg, max_non_penetrating)
                clearance_mode = "bounded_by_skirt_clearance"
            else:
                unclamped_r = min(target_from_leg, effective_leg_r + tight_max_extra)
                clearance_mode = "tight_skirt_clearance"
        else:
            unclamped_r = target_from_leg
            clearance_mode = "leg_interference_margin_only"

        final_r_world, clamped = _clamp_radius(
            unclamped_r, float(part_cfg["min_radius_m"]), float(part_cfg["max_radius_m"])
        )

        coincident = _find_coincident_existing_colliders(
            existing_leg_list,
            shape_type="capsule",
            offset_world=off_world,
            tail_world=tail_world,
            radius_world=final_r_world,
            match_dist_m=match_dist,
            match_rad_tol_m=match_rad_tol,
        )

        node_scale = _mat4_avg_scale(world_matrices[start_node])
        off_local = to_local(start_node, off_world)
        tail_local = to_local(start_node, tail_world)
        collider_obj = {
            "node": start_node,
            "shape": {
                "capsule": {
                    "offset": _round_vec3(off_local),
                    "tail": _round_vec3(tail_local),
                    "radius": _round_float(final_r_world / node_scale),
                }
            },
        }
        basis = {
            "estimation_method": f"{leg_est_src}+{clearance_src}",
            "clearance_mode": clearance_mode,
            "leg_vertex_count": leg_v_count,
            "skirt_sample_count_in_band": skirt_band_count,
            "segment_length_m": _round_float(seg_len),
            "overlap_ratio": _round_float(overlap_ratio),
            "overlap_length_m": _round_float(overlap_len),
            "capsule_t_range": [_round_float(cap_t0), _round_float(cap_t1)],
            "base_leg_radius_m": _round_float(base_leg_r),
            "existing_leg_collider_radius_m": (
                _round_float(existing_leg_r) if existing_leg_r is not None else None
            ),
            "effective_leg_radius_m": _round_float(effective_leg_r),
            "skirt_clearance_radius_m": (
                _round_float(skirt_clearance_r) if skirt_clearance_r is not None else None
            ),
            "interference_margin_ratio": float(part_cfg["interference_margin_ratio"]),
            "interference_padding_m": float(part_cfg["interference_padding_m"]),
            "unclamped_radius_m": _round_float(unclamped_r),
            "final_radius_m": _round_float(final_r_world),
            "clamped": clamped,
            "min_radius_m": float(part_cfg["min_radius_m"]),
            "max_radius_m": float(part_cfg["max_radius_m"]),
            "node_scale": _round_float(node_scale),
        }

        if coincident:
            count_existing += 1
            items.append(
                {
                    "slot": slot_name,
                    "region": region,
                    "node": start_node,
                    "node_name": _node_label(nodes, start_node),
                    "bone": start_bone,
                    "end_node": end_node,
                    "end_bone": end_bone,
                    "shape_type": "capsule",
                    "status": "existing",
                    "status_label_ja": "既存あり",
                    "collider_index": coincident[0],
                    "existing_collider_indices": coincident,
                    "interfering_existing_collider_indices": interfering_ex,
                    "collider": None,
                    "reason": (
                        f"Existing collider(s) {coincident} on {start_bone} already cover the "
                        "skirt-interference guard; preserved without overwriting."
                    ),
                    "basis": basis,
                }
            )
        else:
            new_idx = base_collider_count + len(new_colliders)
            new_colliders.append(collider_obj)
            region_new_indices.setdefault(region, []).append(new_idx)
            count_generated += 1
            items.append(
                {
                    "slot": slot_name,
                    "region": region,
                    "node": start_node,
                    "node_name": _node_label(nodes, start_node),
                    "bone": start_bone,
                    "end_node": end_node,
                    "end_bone": end_bone,
                    "shape_type": "capsule",
                    "status": "generated",
                    "status_label_ja": "自動生成",
                    "collider_index": new_idx,
                    "existing_collider_indices": [],
                    "interfering_existing_collider_indices": interfering_ex,
                    "collider": copy.deepcopy(collider_obj),
                    "reason": (
                        f"Generated skirt-interference guard capsule on {start_bone} -> {end_bone} "
                        f"(radius={_round_float(final_r_world)}m, overlap={_round_float(overlap_ratio)}, "
                        f"{clearance_mode})."
                    ),
                    "basis": basis,
                }
            )

    return items, count_generated, count_existing, count_skipped


def _generate_colliders_from_skirt(
    result: dict[str, Any],
    *,
    hips_node: int,
    bone_to_node: Mapping[str, int],
    nodes: Sequence[Mapping[str, Any]],
    world_matrices: Sequence[list[float]],
    bone_world_verts: Mapping[int, Sequence[tuple[tuple[float, float, float], float]]],
    skirt_envelope: Mapping[str, Any],
    skirt_sample_pts: Sequence[tuple[float, float, float]],
    ve_cfg: Mapping[str, Any],
    col_cfg: Mapping[str, Any],
    existing_v1_by_node: Mapping[int, Sequence[Mapping[str, Any]]],
    vrm0_radii_by_node: Mapping[int, Sequence[float]],
    base_collider_count: int,
    warnings: list[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int, int, int]:
    """Generate additional skirt-interference colliders and append them non-destructively."""
    new_colliders: list[dict[str, Any]] = []
    region_new_indices: dict[str, list[int]] = {}
    world_inv_cache: dict[int, list[float]] = {}

    def _to_local(node_idx: int, pt_world: tuple[float, float, float]) -> tuple[float, float, float]:
        inv = world_inv_cache.get(node_idx)
        if inv is None:
            inv = _mat4_inverse(world_matrices[node_idx])
            world_inv_cache[node_idx] = inv
        return _mat4_transform_point(inv, pt_world)

    hips_items, h_gen, h_ex = _generate_hips_skirt_collider(
        hips_node=hips_node,
        bone_to_node=bone_to_node,
        nodes=nodes,
        world_matrices=world_matrices,
        bone_world_verts=bone_world_verts,
        skirt_envelope=skirt_envelope,
        ve_cfg=ve_cfg,
        col_cfg=col_cfg,
        existing_v1_by_node=existing_v1_by_node,
        vrm0_radii_by_node=vrm0_radii_by_node,
        to_local=_to_local,
        base_collider_count=base_collider_count,
        new_colliders=new_colliders,
        region_new_indices=region_new_indices,
        warnings=warnings,
    )
    leg_items, l_gen, l_ex, l_skip = _generate_leg_skirt_colliders(
        hips_node=hips_node,
        bone_to_node=bone_to_node,
        nodes=nodes,
        world_matrices=world_matrices,
        bone_world_verts=bone_world_verts,
        skirt_envelope=skirt_envelope,
        skirt_sample_pts=skirt_sample_pts,
        ve_cfg=ve_cfg,
        col_cfg=col_cfg,
        existing_v1_by_node=existing_v1_by_node,
        vrm0_radii_by_node=vrm0_radii_by_node,
        to_local=_to_local,
        base_collider_count=base_collider_count,
        new_colliders=new_colliders,
        region_new_indices=region_new_indices,
    )

    items = hips_items + leg_items
    count_generated = h_gen + l_gen
    count_existing = h_ex + l_ex
    count_skipped = l_skip

    generated_groups: list[dict[str, Any]] = []
    if new_colliders:
        if not isinstance(result.get("extensions"), dict):
            result["extensions"] = {}
        ext_dict = result["extensions"]
        if not isinstance(ext_dict.get(SPRING_BONE_EXTENSION_NAME), dict):
            ext_dict[SPRING_BONE_EXTENSION_NAME] = {"specVersion": VRM_SPEC_VERSION}
        sb_dict = ext_dict[SPRING_BONE_EXTENSION_NAME]
        if "specVersion" not in sb_dict:
            sb_dict["specVersion"] = VRM_SPEC_VERSION
        if not isinstance(sb_dict.get("colliders"), list):
            sb_dict["colliders"] = []
        sb_dict["colliders"].extend(new_colliders)

        if bool(col_cfg["create_collider_groups"]):
            if not isinstance(sb_dict.get("colliderGroups"), list):
                sb_dict["colliderGroups"] = []
            cg_list = sb_dict["colliderGroups"]
            for reg_key in ("hips", "left_leg", "right_leg"):
                c_indices = region_new_indices.get(reg_key)
                if not c_indices:
                    continue
                g_idx = len(cg_list)
                g_name = _SKIRT_GROUP_NAMES[reg_key]
                cg_list.append({"name": g_name, "colliders": list(c_indices)})
                generated_groups.append(
                    {
                        "group_index": g_idx,
                        "name": g_name,
                        "region": reg_key,
                        "colliders": list(c_indices),
                    }
                )
        _ensure_extension_used(result, SPRING_BONE_EXTENSION_NAME)

    return items, generated_groups, count_generated, count_existing, count_skipped

# ---------------------------------------------------------------------------
# Public orchestration API, text formatter, file runner, and CLI
# ---------------------------------------------------------------------------


def generate_skirt_colliders(
    gltf: Mapping[str, Any],
    *,
    config: Mapping[str, Any] | None = None,
    config_path: str | Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Detect hips-anchored skirt chains and generate additional leg-interference colliders.

    Returns ``(new_gltf, report)``. Neither ``gltf`` nor ``config`` is mutated.
    Existing ``VRMC_springBone`` colliders, colliderGroups, and springs are never
    overwritten. Ambiguous chains are reported under ``chains.needs_confirmation``
    and are never auto-fitted.
    """
    if config is not None and config_path is not None:
        raise SkirtColliderConfigError(
            "Specify either 'config' or 'config_path', not both."
        )

    validate_gltf(gltf)

    if config is not None:
        cfg = validate_thresholds(config)
        config_source = "<in-memory dict>"
    else:
        cfg_path = Path(config_path) if config_path is not None else DEFAULT_CONFIG_PATH
        cfg = load_thresholds(cfg_path)
        config_source = str(cfg_path)

    result = copy.deepcopy(dict(gltf))
    nodes: list[Mapping[str, Any]] = result["nodes"]
    parent_map, children_map = _build_node_hierarchy(nodes)
    world_matrices = _compute_world_matrices(nodes, parent_map)
    decoded_buffers = _decode_buffers(result)
    skins_decoded = _decode_skins(result, decoded_buffers, len(nodes))
    bone_to_node, node_to_bone, hum_source = _resolve_humanoid_bones(result, nodes)

    _, bone_world_verts = _collect_skinned_and_rigid_vertices(
        result,
        nodes=nodes,
        parent_map=parent_map,
        world_matrices=world_matrices,
        skins_decoded=skins_decoded,
        decoded_buffers=decoded_buffers,
        min_bone_weight=float(cfg["vertex_estimation"]["min_bone_weight"]),
    )

    (
        preserved_colliders,
        existing_v1_by_node,
        preserved_groups,
        vrm0_radii_by_node,
    ) = _inspect_existing_colliders(result, nodes, world_matrices)
    base_collider_count = len(preserved_colliders)

    warnings: list[str] = []
    hips_node = bone_to_node.get("hips")

    confirmed_chains: list[dict[str, Any]] = []
    needs_confirmation_chains: list[dict[str, Any]] = []
    excluded_chains: list[dict[str, Any]] = []

    if hips_node is None:
        warnings.append(
            "Humanoid 'hips' bone could not be resolved; skirt chain detection skipped."
        )
    else:
        (
            confirmed_chains,
            needs_confirmation_chains,
            excluded_chains,
        ) = _detect_and_classify_skirt_chains(
            hips_node=hips_node,
            nodes=nodes,
            children_map=children_map,
            node_to_bone=node_to_bone,
            world_matrices=world_matrices,
            bone_world_verts=bone_world_verts,
            det_cfg=cfg["detection"],
        )

    collider_items: list[dict[str, Any]] = []
    generated_groups: list[dict[str, Any]] = []
    count_generated = 0
    count_existing = 0
    count_skipped = 0

    if confirmed_chains and hips_node is not None:
        skirt_envelope, skirt_sample_pts = _compute_skirt_envelope(
            confirmed_chains=confirmed_chains,
            hips_node=hips_node,
            world_matrices=world_matrices,
            bone_world_verts=bone_world_verts,
            ve_cfg=cfg["vertex_estimation"],
        )
        (
            collider_items,
            generated_groups,
            count_generated,
            count_existing,
            count_skipped,
        ) = _generate_colliders_from_skirt(
            result,
            hips_node=hips_node,
            bone_to_node=bone_to_node,
            nodes=nodes,
            world_matrices=world_matrices,
            bone_world_verts=bone_world_verts,
            skirt_envelope=skirt_envelope,
            skirt_sample_pts=skirt_sample_pts,
            ve_cfg=cfg["vertex_estimation"],
            col_cfg=cfg["colliders"],
            existing_v1_by_node=existing_v1_by_node,
            vrm0_radii_by_node=vrm0_radii_by_node,
            base_collider_count=base_collider_count,
            warnings=warnings,
        )
    else:
        skirt_envelope = {
            "available": False,
            "estimation_method": "none",
            "confirmed_chain_count": 0,
            "skirt_node_count": 0,
            "skirt_vertex_count": 0,
            "sample_point_count": 0,
            "world_y_top": None,
            "world_y_bottom": None,
            "vertical_span_m": None,
            "hips_inner_radius_m": None,
            "hips_outer_radius_m": None,
            "basis": {},
        }
        if hips_node is not None and needs_confirmation_chains:
            warnings.append(
                f"Found {len(needs_confirmation_chains)} ambiguous chain(s) under hips "
                "and 0 confirmed skirt chains; no colliders were auto-fitted "
                "(review chains.needs_confirmation)."
            )
        elif hips_node is not None:
            warnings.append("No skirt cloth bone chains detected under hips.")

    leg_bone_names = (
        "leftUpperLeg",
        "leftLowerLeg",
        "leftFoot",
        "rightUpperLeg",
        "rightLowerLeg",
        "rightFoot",
    )
    leg_bones_resolved = {
        b: bone_to_node[b] for b in leg_bone_names if b in bone_to_node
    }

    report: dict[str, Any] = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "tool": "convert_skirt_collider",
        "config_source": config_source,
        "config_used": copy.deepcopy(cfg),
        "humanoid_resolution": {
            "source": hum_source,
            "hips_node": hips_node,
            "hips_name": _node_label(nodes, hips_node) if hips_node is not None else None,
            "leg_bones": leg_bones_resolved,
        },
        "chains": {
            "confirmed_skirt": confirmed_chains,
            "needs_confirmation": needs_confirmation_chains,
            "excluded": excluded_chains,
        },
        "skirt_envelope": skirt_envelope,
        "colliders": {
            "thresholds_used": copy.deepcopy(cfg["colliders"]),
            "items": collider_items,
            "preserved_existing_colliders": preserved_colliders,
            "preserved_existing_collider_groups": preserved_groups,
            "generated_collider_groups": generated_groups,
        },
        "warnings": warnings,
        "summary": {
            "confirmed_skirt_chains": len(confirmed_chains),
            "needs_confirmation_chains": len(needs_confirmation_chains),
            "excluded_chains": len(excluded_chains),
            "colliders_generated": count_generated,
            "colliders_existing": count_existing,
            "colliders_skipped": count_skipped,
            "preserved_existing_colliders": base_collider_count,
            "total_colliders_before": base_collider_count,
            "total_colliders_after": base_collider_count + count_generated,
            "generated_collider_groups": len(generated_groups),
            "warnings_count": len(warnings),
        },
    }
    return result, report


def format_skirt_collider_report_text(report: Mapping[str, Any]) -> str:
    """Format a human-readable text summary of a skirt collider generation report."""
    s = report["summary"]
    lines = [
        "=== VRM Skirt Collider Generation Report ===",
        f"Config source : {report.get('config_source')}",
        f"Humanoid src  : {report['humanoid_resolution']['source']} "
        f"(hips={report['humanoid_resolution']['hips_name']})",
        f"Chains        : confirmed={s['confirmed_skirt_chains']}, "
        f"needs_confirmation={s['needs_confirmation_chains']}, "
        f"excluded={s['excluded_chains']}",
        f"Colliders     : generated={s['colliders_generated']}, "
        f"existing={s['colliders_existing']}, "
        f"skipped={s['colliders_skipped']} "
        f"(total: {s['total_colliders_before']} -> {s['total_colliders_after']})",
    ]
    env = report.get("skirt_envelope", {})
    if env.get("available"):
        lines.append(
            f"Skirt envelope: method={env['estimation_method']}, "
            f"Y=[{env['world_y_bottom']}, {env['world_y_top']}]m, "
            f"hips_inner_r={env['hips_inner_radius_m']}m"
        )

    confirmed = report["chains"]["confirmed_skirt"]
    if confirmed:
        lines.append("\n[Confirmed Skirt Chains]")
        for ch in confirmed:
            lines.append(
                f"  - {ch['root_name']} ({len(ch['nodes'])} joints, "
                f"len={ch['chain_length_m']}m, down={ch['downward_ratio']}, "
                f"kw={ch['matched_keywords']})"
            )

    amb = report["chains"]["needs_confirmation"]
    if amb:
        lines.append("\n[Needs Confirmation (Not Auto-Fitted)]")
        for ch in amb:
            lines.append(
                f"  - {ch['root_name']} [{ch['ambiguity_code']}]: {ch['reason']}"
            )

    items = report["colliders"]["items"]
    if items:
        lines.append("\n[Collider Placements]")
        for it in items:
            lines.append(
                f"  - {it['slot']} ({it['status']} / {it['status_label_ja']}): {it['reason']}"
            )

    if report.get("warnings"):
        lines.append("\n[Warnings]")
        for w in report["warnings"]:
            lines.append(f"  ! {w}")

    return "\n".join(lines) + "\n"


def _same_path(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return a.absolute() == b.absolute()


def generate_skirt_colliders_file(
    input_path: str | Path,
    output_path: str | Path,
    *,
    report_path: str | Path | None = None,
    text_report_path: str | Path | None = None,
    config_path: str | Path | None = None,
    indent: int = 2,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run skirt collider generation on a glTF JSON file without overwriting inputs.

    Validates paths, loads and processes completely in memory, and writes output
    files only after generation succeeds.
    """
    if not _is_int(indent) or int(indent) < 0:
        raise SkirtColliderInputError(f"indent must be a non-negative integer, got {indent!r}.")

    in_p = Path(input_path)
    out_p = Path(output_path)
    cfg_p = Path(config_path) if config_path is not None else DEFAULT_CONFIG_PATH
    rep_p = Path(report_path) if report_path is not None else None
    txt_p = Path(text_report_path) if text_report_path is not None else None

    if _same_path(in_p, out_p):
        raise SkirtColliderInputError(
            f"Refusing to overwrite input file '{in_p}'; specify a distinct output path."
        )
    if _same_path(cfg_p, out_p):
        raise SkirtColliderInputError(
            f"Refusing to overwrite config file '{cfg_p}'; specify a distinct output path."
        )
    if rep_p is not None:
        if _same_path(rep_p, in_p) or _same_path(rep_p, cfg_p) or _same_path(rep_p, out_p):
            raise SkirtColliderInputError(
                f"Report path '{rep_p}' must be distinct from input, output, and config paths."
            )
    if txt_p is not None:
        if (
            _same_path(txt_p, in_p)
            or _same_path(txt_p, cfg_p)
            or _same_path(txt_p, out_p)
            or (rep_p is not None and _same_path(txt_p, rep_p))
        ):
            raise SkirtColliderInputError(
                f"Text report path '{txt_p}' must be distinct from input, output, report, and config paths."
            )

    try:
        raw_text = in_p.read_text(encoding="utf-8")
    except OSError as exc:
        raise SkirtColliderInputError(f"Failed to read input file '{in_p}': {exc}") from exc
    try:
        gltf_data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise SkirtColliderInputError(f"Invalid JSON in input file '{in_p}': {exc}") from exc

    updated, report = generate_skirt_colliders(gltf_data, config_path=config_path)

    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_text(
        json.dumps(updated, indent=int(indent), ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    if rep_p is not None:
        rep_p.parent.mkdir(parents=True, exist_ok=True)
        rep_p.write_text(
            json.dumps(report, indent=int(indent), ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    if txt_p is not None:
        txt_p.parent.mkdir(parents=True, exist_ok=True)
        txt_p.write_text(format_skirt_collider_report_text(report), encoding="utf-8")

    return updated, report


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="convert_skirt_collider.py",
        description=(
            "Detect skirt cloth bone chains under hips and generate additional "
            "VRMC_springBone colliders premised on leg-collider interference."
        ),
    )
    parser.add_argument("input", help="Input glTF 2.0 JSON file path.")
    parser.add_argument(
        "-o",
        "--output",
        default=None,
        help="Output glTF JSON path (default: <stem>.skirt_colliders.json).",
    )
    parser.add_argument(
        "-r",
        "--report",
        default=None,
        help="Output basis report JSON path (default: <stem>.skirt_collider_report.json).",
    )
    parser.add_argument(
        "--text-report",
        default=None,
        help="Optional path to write human-readable text summary report.",
    )
    parser.add_argument(
        "--config",
        default=None,
        help=f"External thresholds JSON config path (default: {DEFAULT_CONFIG_PATH}).",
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
        else in_path.with_name(f"{in_path.stem}.skirt_colliders.json")
    )
    rep_path = (
        Path(args.report)
        if args.report is not None
        else in_path.with_name(f"{in_path.stem}.skirt_collider_report.json")
    )

    try:
        _, report = generate_skirt_colliders_file(
            input_path=in_path,
            output_path=out_path,
            report_path=rep_path,
            text_report_path=args.text_report,
            config_path=args.config,
            indent=args.indent,
        )
    except (SkirtColliderError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    s = report["summary"]
    print(
        "Skirt collider generation complete: "
        f"chains(confirmed={s['confirmed_skirt_chains']}, "
        f"needs_confirmation={s['needs_confirmation_chains']}, "
        f"excluded={s['excluded_chains']}), "
        f"colliders(generated={s['colliders_generated']}, "
        f"existing={s['colliders_existing']}, "
        f"skipped={s['colliders_skipped']}, "
        f"total={s['total_colliders_before']}->{s['total_colliders_after']}). "
        f"Output: {out_path} | Report: {rep_path}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
