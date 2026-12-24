"""Automatic VRM 1.0 annotation generator (firstPerson + SpringBone colliders).

Adjacent module to ``convert_rules.py``, ``convert_apply.py``,
``convert_batch.py``, ``convert_twist.py``, ``convert_expressions.py``,
``convert_mtoon.py``, and ``vrm_lint.py`` (without modifying any existing
module or its public API).

Takes a glTF 2.0 JSON dictionary (with embedded base64 buffers containing
vertex positions and skin weights) and returns a NEW glTF JSON dictionary
together with a structured generation-basis report:

1. ``VRMC_vrm.firstPerson.meshAnnotations`` (``thirdPersonOnly`` / ``both`` /
   ``firstPersonOnly``) derived from per-mesh head-bone weight dominance.
   Meshes near a threshold boundary or with mixed head/body dominance are NOT
   auto-annotated and are reported as ``needs_confirmation`` ("要確認").
2. ``VRMC_springBone.colliders`` (capsule / sphere) placed on torso, arm, and
   leg humanoid bones from estimated vertex dimensions plus configured safety
   margins.

Design guarantees:
- Pure Python standard library only, no network access.
- All decision thresholds, margins, percentiles, and clamp bounds live in an
  external JSON configuration file (default: ``rules/annotate_thresholds.json``)
  and the values actually applied are echoed in the returned report.
- Non-destructive: never mutates the input glTF dict or config dict, never
  overwrites existing firstPerson annotations or SpringBone colliders (reports
  them as ``existing`` / "既存あり"), and never overwrites input files in CLI
  or file mode.
- Optional geometry summary JSON input (``schema_version: 1``) allows
  buffer-less glTF inputs to estimate SpringBone body colliders for summarized
  humanoid bones while leaving uncovered items degraded with
  ``missing_buffer_data``.
- Out of scope: SpringBone joint/stiffness tuning and skirt/cloth collider
  heuristics (basic arm / leg / torso body colliders only).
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

import glb_io

REPORT_SCHEMA_VERSION = 1
CONFIG_SCHEMA_VERSIONS = frozenset({1})
GEOMETRY_SUMMARY_SCHEMA_VERSION = 1
GEOMETRY_SUMMARY_SCHEMA_VERSIONS = frozenset({1})
GEOMETRY_SUMMARY_TOP_LEVEL_KEYS = frozenset({"schema_version", "description", "bones"})
GEOMETRY_SUMMARY_BONE_KEYS = frozenset({"raw_radius_m", "local_offset", "vertex_count"})
DEFAULT_CONFIG_PATH = (
    Path(__file__).resolve().parent / "rules" / "annotate_thresholds.json"
)

VRM_EXTENSION_NAME = "VRMC_vrm"
SPRING_BONE_EXTENSION_NAME = "VRMC_springBone"
VRM_SPEC_VERSION = "1.0"

VALID_FIRST_PERSON_TYPES = frozenset(
    {"auto", "both", "thirdPersonOnly", "firstPersonOnly"}
)
REQUIRED_PART_CATEGORIES: tuple[str, ...] = ("arm", "leg", "torso")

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

# Fallback node-name aliases (lowercased, stripped of common rig prefixes and
# non-alphanumeric separators) for bare glTF inputs lacking humanoid metadata.
_HUMANOID_BONE_ALIASES: dict[str, tuple[str, ...]] = {
    "hips": ("hips", "pelvis", "hip", "rootbone"),
    "spine": ("spine", "spine1", "spine01"),
    "chest": ("chest", "spine2", "spine02"),
    "upperChest": ("upperchest", "spine3", "spine03"),
    "neck": ("neck", "neck1"),
    "head": ("head",),
    "leftUpperArm": (
        "leftupperarm",
        "upperarml",
        "lupperarm",
        "leftarm",
        "arml",
        "larm",
        "leftshoulderarm",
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
        "rightshoulderarm",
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
}

# Standard arm / leg / torso body collider slots (VRM 1.0 VRMC_springBone).
_COLLIDER_SLOTS: tuple[dict[str, Any], ...] = (
    {
        "slot": "torso_hips",
        "region": "torso",
        "part_category": "torso",
        "shape_type": "sphere",
        "bone": "hips",
        "end_bone_candidates": ("spine", "chest", "upperChest", "neck"),
        "optional_if_bone_missing": False,
    },
    {
        "slot": "torso_spine",
        "region": "torso",
        "part_category": "torso",
        "shape_type": "capsule",
        "bone": "spine",
        "end_bone_candidates": ("chest", "upperChest", "neck", "head"),
        "optional_if_bone_missing": False,
    },
    {
        "slot": "torso_chest",
        "region": "torso",
        "part_category": "torso",
        "shape_type": "capsule",
        "bone": "chest",
        "end_bone_candidates": ("upperChest", "neck", "head"),
        "optional_if_bone_missing": False,
    },
    {
        "slot": "torso_upper_chest",
        "region": "torso",
        "part_category": "torso",
        "shape_type": "capsule",
        "bone": "upperChest",
        "end_bone_candidates": ("neck", "head"),
        "optional_if_bone_missing": True,
    },
    {
        "slot": "left_upper_arm",
        "region": "left_arm",
        "part_category": "arm",
        "shape_type": "capsule",
        "bone": "leftUpperArm",
        "end_bone_candidates": ("leftLowerArm",),
        "optional_if_bone_missing": False,
    },
    {
        "slot": "left_lower_arm",
        "region": "left_arm",
        "part_category": "arm",
        "shape_type": "capsule",
        "bone": "leftLowerArm",
        "end_bone_candidates": ("leftHand",),
        "optional_if_bone_missing": False,
    },
    {
        "slot": "right_upper_arm",
        "region": "right_arm",
        "part_category": "arm",
        "shape_type": "capsule",
        "bone": "rightUpperArm",
        "end_bone_candidates": ("rightLowerArm",),
        "optional_if_bone_missing": False,
    },
    {
        "slot": "right_lower_arm",
        "region": "right_arm",
        "part_category": "arm",
        "shape_type": "capsule",
        "bone": "rightLowerArm",
        "end_bone_candidates": ("rightHand",),
        "optional_if_bone_missing": False,
    },
    {
        "slot": "left_upper_leg",
        "region": "left_leg",
        "part_category": "leg",
        "shape_type": "capsule",
        "bone": "leftUpperLeg",
        "end_bone_candidates": ("leftLowerLeg",),
        "optional_if_bone_missing": False,
    },
    {
        "slot": "left_lower_leg",
        "region": "left_leg",
        "part_category": "leg",
        "shape_type": "capsule",
        "bone": "leftLowerLeg",
        "end_bone_candidates": ("leftFoot",),
        "optional_if_bone_missing": False,
    },
    {
        "slot": "right_upper_leg",
        "region": "right_leg",
        "part_category": "leg",
        "shape_type": "capsule",
        "bone": "rightUpperLeg",
        "end_bone_candidates": ("rightLowerLeg",),
        "optional_if_bone_missing": False,
    },
    {
        "slot": "right_lower_leg",
        "region": "right_leg",
        "part_category": "leg",
        "shape_type": "capsule",
        "bone": "rightLowerLeg",
        "end_bone_candidates": ("rightFoot",),
        "optional_if_bone_missing": False,
    },
)

_REGION_GROUP_NAMES: dict[str, str] = {
    "torso": "auto_torso",
    "left_arm": "auto_left_arm",
    "right_arm": "auto_right_arm",
    "left_leg": "auto_left_leg",
    "right_leg": "auto_right_leg",
}

GEOMETRY_SUMMARY_ALLOWED_BONES: frozenset[str] = frozenset(
    str(slot["bone"]) for slot in _COLLIDER_SLOTS
)
_BONE_TO_COLLIDER_SLOT: dict[str, str] = {
    str(slot["bone"]): str(slot["slot"]) for slot in _COLLIDER_SLOTS
}

# Formal minimal schema definition for optional per-bone geometry summary JSON.
# Derived strictly from the mesh-vertex quantities consumed by
# ``_estimate_capsule_collider`` and ``_estimate_sphere_collider``:
#   - ``raw_radius_m`` (required): pre-margin radial estimate in meters (> 0)
#   - ``local_offset`` (optional): [x, y, z] offset in bone-local coordinates
#     (capsule ``local_axis_offset`` / sphere ``local_centroid_offset``;
#     defaults to [0.0, 0.0, 0.0] when omitted)
#   - ``vertex_count`` (optional): summarized weighted vertex sample count
#     (integer >= 1; checked against ``colliders.min_vertex_count`` when given)
GEOMETRY_SUMMARY_SCHEMA_SPEC: dict[str, Any] = {
    "schema_version": GEOMETRY_SUMMARY_SCHEMA_VERSION,
    "top_level": {
        "required": ["schema_version", "bones"],
        "optional": ["description"],
        "additional_properties": False,
    },
    "bones": {
        "allowed_keys": sorted(GEOMETRY_SUMMARY_ALLOWED_BONES),
        "entry": {
            "required": {
                "raw_radius_m": {
                    "type": "number",
                    "exclusive_minimum": 0.0,
                    "unit": "meters",
                    "description": (
                        "Estimated raw radial distance in meters before "
                        "annotate_thresholds margin, padding, and clamp."
                    ),
                },
            },
            "optional": {
                "local_offset": {
                    "type": "array[number, 3]",
                    "default": [0.0, 0.0, 0.0],
                    "unit": "bone_local",
                    "description": (
                        "Optional 3D offset [x, y, z] in the bone's local "
                        "coordinate space (capsule axis offset or sphere centroid)."
                    ),
                },
                "vertex_count": {
                    "type": "integer",
                    "minimum": 1,
                    "description": (
                        "Optional count of weighted mesh vertices summarized for "
                        "this bone (checked against colliders.min_vertex_count)."
                    ),
                },
            },
            "additional_properties": False,
        },
    },
}


class AnnotateError(ValueError):
    """Base exception for VRM auto-annotation errors."""


class AnnotateInputError(AnnotateError):
    """Raised when glTF JSON input or CLI arguments fail validation."""


class AnnotateConfigError(AnnotateError):
    """Raised when external threshold configuration cannot be loaded or validated."""


class AnnotateGeometrySummaryError(AnnotateError):
    """Raised when geometry summary input cannot be loaded or fails schema validation."""


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _round_float(value: float, digits: int = _ROUND_DIGITS) -> float:
    rounded = round(float(value), digits)
    return 0.0 if rounded == 0.0 else rounded


def _round_vec3(v: Sequence[float], digits: int = _ROUND_DIGITS) -> list[float]:
    return [
        _round_float(v[0], digits),
        _round_float(v[1], digits),
        _round_float(v[2], digits),
    ]


def _normalize_bone_name(name: str) -> str:
    """Normalize a node name for fallback humanoid bone alias matching."""
    s = name.strip().lower()
    s = re.sub(
        r"^(?:mixamorig[:_]?|bip0*\d+[\s_:-]*|armature[:_/]|skeleton[:_/])",
        "",
        s,
    )
    vroid_match = re.match(r"^j_bip_([clr])_(.+)$", s)
    if vroid_match:
        side, rest = vroid_match.groups()
        rest_clean = re.sub(r"[^a-z0-9]", "", rest)
        if side == "l":
            return "left" + rest_clean
        if side == "r":
            return "right" + rest_clean
        return rest_clean
    return re.sub(r"[^a-z0-9]", "", s)


def _percentile(values: Sequence[float], q: float) -> float:
    """Compute linear-interpolated percentile for ``q`` in ``[0.0, 1.0]``."""
    if not values:
        raise ValueError("Cannot compute percentile of an empty sequence.")
    ordered = sorted(float(v) for v in values)
    n = len(ordered)
    if n == 1 or q <= 0.0:
        return ordered[0]
    if q >= 1.0:
        return ordered[-1]
    pos = q * (n - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return ordered[lo]
    frac = pos - lo
    return ordered[lo] * (1.0 - frac) + ordered[hi] * frac


# ---------------------------------------------------------------------------
# External threshold configuration loading & validation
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
        raise AnnotateConfigError(
            f"Invalid threshold config at '{path}': expected finite number, got {value!r}."
        )
    fval = float(value)
    if min_val is not None:
        if strict_min and fval <= min_val:
            raise AnnotateConfigError(
                f"Invalid threshold config at '{path}': must be > {min_val}, got {fval}."
            )
        if not strict_min and fval < min_val:
            raise AnnotateConfigError(
                f"Invalid threshold config at '{path}': must be >= {min_val}, got {fval}."
            )
    if max_val is not None and fval > max_val:
        raise AnnotateConfigError(
            f"Invalid threshold config at '{path}': must be <= {max_val}, got {fval}."
        )
    return fval


def _check_bool(value: Any, path: str) -> bool:
    if not isinstance(value, bool):
        raise AnnotateConfigError(
            f"Invalid threshold config at '{path}': expected boolean, got {value!r}."
        )
    return value


def _check_int_min(value: Any, path: str, min_val: int) -> int:
    if not _is_int(value) or int(value) < min_val:
        raise AnnotateConfigError(
            f"Invalid threshold config at '{path}': expected integer >= {min_val}, got {value!r}."
        )
    return int(value)


def _check_str_list(value: Any, path: str) -> list[str]:
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item.strip() != "" for item in value
    ):
        raise AnnotateConfigError(
            f"Invalid threshold config at '{path}': expected list of non-empty strings."
        )
    return [str(item) for item in value]


def validate_thresholds(config: Any) -> dict[str, Any]:
    """Validate an auto-annotation threshold config dict and return a normalized copy."""
    if not isinstance(config, Mapping):
        raise AnnotateConfigError(
            f"Threshold config root must be a JSON object, got {type(config).__name__}."
        )
    sv = config.get("schema_version")
    if not _is_int(sv) or int(sv) not in CONFIG_SCHEMA_VERSIONS:
        raise AnnotateConfigError(
            f"Unsupported threshold config schema_version {sv!r}; "
            f"supported: {sorted(CONFIG_SCHEMA_VERSIONS)}."
        )

    fp_raw = config.get("first_person")
    if not isinstance(fp_raw, Mapping):
        raise AnnotateConfigError("Threshold config missing object 'first_person'.")

    third_min = _check_float_range(
        fp_raw.get("head_dominance_third_person_min"),
        "first_person.head_dominance_third_person_min",
        min_val=0.0,
        max_val=1.0,
    )
    both_max = _check_float_range(
        fp_raw.get("head_dominance_both_max"),
        "first_person.head_dominance_both_max",
        min_val=0.0,
        max_val=1.0,
    )
    if both_max > third_min:
        raise AnnotateConfigError(
            "Invalid threshold config: first_person.head_dominance_both_max "
            f"({both_max}) must be <= head_dominance_third_person_min ({third_min})."
        )
    margin = _check_float_range(
        fp_raw.get("threshold_margin"),
        "first_person.threshold_margin",
        min_val=0.0,
        max_val=0.5,
    )
    if both_max - margin < 0.0:
        raise AnnotateConfigError(
            "Invalid threshold config: head_dominance_both_max - threshold_margin "
            f"({both_max - margin:.6f}) must be >= 0.0."
        )
    if third_min + margin > 1.0:
        raise AnnotateConfigError(
            "Invalid threshold config: head_dominance_third_person_min + threshold_margin "
            f"({third_min + margin:.6f}) must be <= 1.0."
        )

    weight_eps = _check_float_range(
        fp_raw.get("weight_epsilon"),
        "first_person.weight_epsilon",
        min_val=0.0,
        max_val=0.1,
    )
    include_head_desc = _check_bool(
        fp_raw.get("include_head_descendants"),
        "first_person.include_head_descendants",
    )
    fp_only_patterns = _check_str_list(
        fp_raw.get("first_person_only_name_patterns"),
        "first_person.first_person_only_name_patterns",
    )

    col_raw = config.get("colliders")
    if not isinstance(col_raw, Mapping):
        raise AnnotateConfigError("Threshold config missing object 'colliders'.")

    min_bone_weight = _check_float_range(
        col_raw.get("min_bone_weight"),
        "colliders.min_bone_weight",
        min_val=0.0,
        max_val=1.0,
        strict_min=True,
    )
    min_vertex_count = _check_int_min(
        col_raw.get("min_vertex_count"),
        "colliders.min_vertex_count",
        1,
    )
    axial_min_ratio = _check_float_range(
        col_raw.get("axial_min_ratio"),
        "colliders.axial_min_ratio",
    )
    axial_max_ratio = _check_float_range(
        col_raw.get("axial_max_ratio"),
        "colliders.axial_max_ratio",
    )
    if axial_min_ratio >= axial_max_ratio:
        raise AnnotateConfigError(
            "Invalid threshold config: colliders.axial_min_ratio "
            f"({axial_min_ratio}) must be < axial_max_ratio ({axial_max_ratio})."
        )
    capsule_end_inset_ratio = _check_float_range(
        col_raw.get("capsule_end_inset_ratio"),
        "colliders.capsule_end_inset_ratio",
        min_val=0.0,
        max_val=0.45,
    )
    min_segment_length_m = _check_float_range(
        col_raw.get("min_segment_length_m"),
        "colliders.min_segment_length_m",
        min_val=0.0,
        strict_min=True,
    )
    global_min_radius = _check_float_range(
        col_raw.get("min_radius_m"),
        "colliders.min_radius_m",
        min_val=0.0,
        strict_min=True,
    )
    global_max_radius = _check_float_range(
        col_raw.get("max_radius_m"),
        "colliders.max_radius_m",
        min_val=global_min_radius,
    )
    create_collider_groups = _check_bool(
        col_raw.get("create_collider_groups"),
        "colliders.create_collider_groups",
    )

    parts_raw = col_raw.get("parts")
    if not isinstance(parts_raw, Mapping):
        raise AnnotateConfigError("Threshold config missing object 'colliders.parts'.")

    normalized_parts: dict[str, dict[str, Any]] = {}
    for part_name in REQUIRED_PART_CATEGORIES:
        p_raw = parts_raw.get(part_name)
        if not isinstance(p_raw, Mapping):
            raise AnnotateConfigError(
                f"Threshold config missing object 'colliders.parts.{part_name}'."
            )
        p_prefix = f"colliders.parts.{part_name}"
        p_min_r = _check_float_range(
            p_raw.get("min_radius_m", global_min_radius),
            f"{p_prefix}.min_radius_m",
            min_val=0.0,
            strict_min=True,
        )
        p_max_r = _check_float_range(
            p_raw.get("max_radius_m", global_max_radius),
            f"{p_prefix}.max_radius_m",
            min_val=p_min_r,
        )
        normalized_parts[part_name] = {
            "radius_percentile": _check_float_range(
                p_raw.get("radius_percentile"),
                f"{p_prefix}.radius_percentile",
                min_val=0.0,
                max_val=1.0,
            ),
            "radius_margin_ratio": _check_float_range(
                p_raw.get("radius_margin_ratio"),
                f"{p_prefix}.radius_margin_ratio",
                min_val=0.0,
            ),
            "radius_padding_m": _check_float_range(
                p_raw.get("radius_padding_m"),
                f"{p_prefix}.radius_padding_m",
                min_val=0.0,
            ),
            "fallback_radius_length_ratio": _check_float_range(
                p_raw.get("fallback_radius_length_ratio"),
                f"{p_prefix}.fallback_radius_length_ratio",
                min_val=0.0,
                strict_min=True,
            ),
            "min_radius_m": p_min_r,
            "max_radius_m": p_max_r,
        }
        if isinstance(p_raw.get("basis"), str):
            normalized_parts[part_name]["basis"] = p_raw["basis"]

    normalized: dict[str, Any] = {
        "schema_version": int(sv),
        "first_person": {
            "head_dominance_third_person_min": third_min,
            "head_dominance_both_max": both_max,
            "threshold_margin": margin,
            "effective_third_person_min": _round_float(third_min + margin),
            "effective_both_max": _round_float(both_max - margin),
            "weight_epsilon": weight_eps,
            "include_head_descendants": include_head_desc,
            "first_person_only_name_patterns": list(fp_only_patterns),
        },
        "colliders": {
            "min_bone_weight": min_bone_weight,
            "min_vertex_count": min_vertex_count,
            "axial_min_ratio": axial_min_ratio,
            "axial_max_ratio": axial_max_ratio,
            "capsule_end_inset_ratio": capsule_end_inset_ratio,
            "min_segment_length_m": min_segment_length_m,
            "min_radius_m": global_min_radius,
            "max_radius_m": global_max_radius,
            "create_collider_groups": create_collider_groups,
            "parts": normalized_parts,
        },
    }
    if isinstance(config.get("description"), str):
        normalized["description"] = config["description"]
    if isinstance(fp_raw.get("basis"), str):
        normalized["first_person"]["basis"] = fp_raw["basis"]
    if isinstance(col_raw.get("basis"), str):
        normalized["colliders"]["basis"] = col_raw["basis"]
    return normalized


def load_thresholds(
    config_path: str | Path | None = None,
) -> tuple[dict[str, Any], str]:
    """Load and validate an external JSON threshold config file.

    Returns ``(validated_config, resolved_path_str)``.
    """
    path = DEFAULT_CONFIG_PATH if config_path is None else Path(config_path)
    if not path.is_file():
        raise AnnotateConfigError(f"Threshold config file not found: {path}")
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise AnnotateConfigError(
            f"Failed to read threshold config '{path}': {exc}"
        ) from exc
    try:
        raw_data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise AnnotateConfigError(
            f"Invalid JSON in threshold config '{path}': {exc}"
        ) from exc
    validated = validate_thresholds(raw_data)
    return validated, str(path.resolve())


# ---------------------------------------------------------------------------
# Optional geometry summary JSON loading & strict schema validation
# ---------------------------------------------------------------------------


def validate_geometry_summary(summary: Any) -> dict[str, Any]:
    """Validate a per-bone geometry summary JSON dict and return a normalized copy.

    Strictly rejects unknown keys, wrong types, non-finite numbers, invalid
    ranges, and missing required fields with ``AnnotateGeometrySummaryError``.
    Never mutates ``summary``.
    """
    if not isinstance(summary, Mapping):
        raise AnnotateGeometrySummaryError(
            "Invalid geometry summary: root must be a JSON object, "
            f"got {type(summary).__name__}."
        )

    unknown_top = sorted(
        str(k) for k in summary.keys() if k not in GEOMETRY_SUMMARY_TOP_LEVEL_KEYS
    )
    if unknown_top:
        raise AnnotateGeometrySummaryError(
            f"Invalid geometry summary: unknown top-level key(s) {unknown_top}; "
            f"allowed keys: {sorted(GEOMETRY_SUMMARY_TOP_LEVEL_KEYS)}."
        )

    if "schema_version" not in summary:
        raise AnnotateGeometrySummaryError(
            "Invalid geometry summary: missing required field 'schema_version'."
        )
    sv = summary["schema_version"]
    if not _is_int(sv) or int(sv) not in GEOMETRY_SUMMARY_SCHEMA_VERSIONS:
        raise AnnotateGeometrySummaryError(
            f"Invalid geometry summary: unsupported schema_version {sv!r}; "
            f"supported: {sorted(GEOMETRY_SUMMARY_SCHEMA_VERSIONS)}."
        )

    if "description" in summary and not isinstance(summary["description"], str):
        raise AnnotateGeometrySummaryError(
            "Invalid geometry summary at 'description': expected string, "
            f"got {type(summary['description']).__name__}."
        )

    if "bones" not in summary:
        raise AnnotateGeometrySummaryError(
            "Invalid geometry summary: missing required field 'bones'."
        )
    bones_raw = summary["bones"]
    if not isinstance(bones_raw, Mapping):
        raise AnnotateGeometrySummaryError(
            "Invalid geometry summary at 'bones': expected JSON object, "
            f"got {type(bones_raw).__name__}."
        )

    normalized_bones: dict[str, dict[str, Any]] = {}
    for bone_name, bone_entry in bones_raw.items():
        if not isinstance(bone_name, str) or bone_name not in GEOMETRY_SUMMARY_ALLOWED_BONES:
            raise AnnotateGeometrySummaryError(
                f"Invalid geometry summary: unknown bone key {bone_name!r} in 'bones'; "
                f"allowed collider bones: {sorted(GEOMETRY_SUMMARY_ALLOWED_BONES)}."
            )
        if not isinstance(bone_entry, Mapping):
            raise AnnotateGeometrySummaryError(
                f"Invalid geometry summary at 'bones.{bone_name}': expected JSON object, "
                f"got {type(bone_entry).__name__}."
            )
        unknown_bone_keys = sorted(
            str(k) for k in bone_entry.keys() if k not in GEOMETRY_SUMMARY_BONE_KEYS
        )
        if unknown_bone_keys:
            raise AnnotateGeometrySummaryError(
                f"Invalid geometry summary at 'bones.{bone_name}': unknown key(s) "
                f"{unknown_bone_keys}; allowed keys: {sorted(GEOMETRY_SUMMARY_BONE_KEYS)}."
            )

        if "raw_radius_m" not in bone_entry:
            raise AnnotateGeometrySummaryError(
                f"Invalid geometry summary at 'bones.{bone_name}': "
                "missing required field 'raw_radius_m'."
            )
        raw_r = bone_entry["raw_radius_m"]
        if not _is_number(raw_r) or float(raw_r) <= 0.0:
            raise AnnotateGeometrySummaryError(
                f"Invalid geometry summary at 'bones.{bone_name}.raw_radius_m': "
                f"expected finite number > 0, got {raw_r!r}."
            )
        norm_entry: dict[str, Any] = {"raw_radius_m": float(raw_r)}

        if "local_offset" in bone_entry:
            lo = bone_entry["local_offset"]
            if (
                not isinstance(lo, list)
                or len(lo) != 3
                or not all(_is_number(v) for v in lo)
            ):
                raise AnnotateGeometrySummaryError(
                    f"Invalid geometry summary at 'bones.{bone_name}.local_offset': "
                    f"expected list of 3 finite numbers, got {lo!r}."
                )
            norm_entry["local_offset"] = [float(lo[0]), float(lo[1]), float(lo[2])]

        if "vertex_count" in bone_entry:
            vc = bone_entry["vertex_count"]
            if not _is_int(vc) or int(vc) < 1:
                raise AnnotateGeometrySummaryError(
                    f"Invalid geometry summary at 'bones.{bone_name}.vertex_count': "
                    f"expected integer >= 1, got {vc!r}."
                )
            norm_entry["vertex_count"] = int(vc)

        normalized_bones[bone_name] = norm_entry

    normalized: dict[str, Any] = {
        "schema_version": int(sv),
        "bones": normalized_bones,
    }
    if "description" in summary:
        normalized["description"] = str(summary["description"])
    return normalized


def load_geometry_summary(
    summary_path: str | Path,
) -> tuple[dict[str, Any], str]:
    """Load and validate a geometry summary JSON file.

    Returns ``(validated_summary, resolved_path_str)``.
    """
    path = Path(summary_path)
    if not path.is_file():
        raise AnnotateGeometrySummaryError(
            f"Geometry summary file not found: {path}"
        )
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise AnnotateGeometrySummaryError(
            f"Failed to read geometry summary '{path}': {exc}"
        ) from exc
    try:
        raw_data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise AnnotateGeometrySummaryError(
            f"Invalid JSON in geometry summary '{path}': {exc}"
        ) from exc
    validated = validate_geometry_summary(raw_data)
    return validated, str(path.resolve())


def _resolve_geometry_summary(
    geometry_summary: Mapping[str, Any] | str | Path | None,
) -> tuple[dict[str, Any] | None, str | None]:
    if geometry_summary is None:
        return None, None
    if isinstance(geometry_summary, (str, Path)):
        return load_geometry_summary(geometry_summary)
    if isinstance(geometry_summary, Mapping):
        return validate_geometry_summary(geometry_summary), "<in-memory>"
    raise AnnotateGeometrySummaryError(
        "Invalid geometry_summary: expected dict (Mapping), file path, or None, "
        f"got {type(geometry_summary).__name__}."
    )


# ---------------------------------------------------------------------------
# glTF 2.0 3D vector & column-major 4x4 matrix math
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


def _mat4_identity() -> list[float]:
    return [
        1.0, 0.0, 0.0, 0.0,
        0.0, 1.0, 0.0, 0.0,
        0.0, 0.0, 1.0, 0.0,
        0.0, 0.0, 0.0, 1.0,
    ]


def _mat4_mul(a: Sequence[float], b: Sequence[float]) -> list[float]:
    """Multiply two column-major 4x4 matrices ``a * b``."""
    out = [0.0] * 16
    for c in range(4):
        bc0 = b[c * 4 + 0]
        bc1 = b[c * 4 + 1]
        bc2 = b[c * 4 + 2]
        bc3 = b[c * 4 + 3]
        for r in range(4):
            out[c * 4 + r] = (
                a[0 * 4 + r] * bc0
                + a[1 * 4 + r] * bc1
                + a[2 * 4 + r] * bc2
                + a[3 * 4 + r] * bc3
            )
    return out


def _mat4_from_trs(
    translation: Sequence[float],
    rotation: Sequence[float],
    scale: Sequence[float],
) -> list[float]:
    """Build a column-major 4x4 matrix from glTF ``T * R * S``."""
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

    r00 = 1.0 - 2.0 * (yy + zz)
    r01 = 2.0 * (xy - wz)
    r02 = 2.0 * (xz + wy)
    r10 = 2.0 * (xy + wz)
    r11 = 1.0 - 2.0 * (xx + zz)
    r12 = 2.0 * (yz - wx)
    r20 = 2.0 * (xz - wy)
    r21 = 2.0 * (yz + wx)
    r22 = 1.0 - 2.0 * (xx + yy)

    return [
        r00 * sx, r10 * sx, r20 * sx, 0.0,
        r01 * sy, r11 * sy, r21 * sy, 0.0,
        r02 * sz, r12 * sz, r22 * sz, 0.0,
        tx, ty, tz, 1.0,
    ]


def _mat4_inverse(m: Sequence[float]) -> list[float]:
    """Invert a column-major 4x4 matrix via Gauss-Jordan partial pivoting."""
    aug: list[list[float]] = []
    for r in range(4):
        row = [float(m[c * 4 + r]) for c in range(4)] + [
            1.0 if r == c else 0.0 for c in range(4)
        ]
        aug.append(row)

    for col in range(4):
        pivot_row = max(range(col, 4), key=lambda r: abs(aug[r][col]))
        pivot_val = aug[pivot_row][col]
        if abs(pivot_val) < _MATRIX_SINGULAR_EPS:
            raise AnnotateInputError(
                "Encountered a singular 4x4 node transform matrix."
            )
        if pivot_row != col:
            aug[col], aug[pivot_row] = aug[pivot_row], aug[col]
        inv_p = 1.0 / aug[col][col]
        aug[col] = [v * inv_p for v in aug[col]]
        for r in range(4):
            if r == col:
                continue
            factor = aug[r][col]
            if factor != 0.0:
                aug[r] = [aug[r][j] - factor * aug[col][j] for j in range(8)]

    out = [0.0] * 16
    for c in range(4):
        for r in range(4):
            out[c * 4 + r] = aug[r][4 + c]
    return out


def _mat4_transform_point(
    m: Sequence[float], p: Sequence[float]
) -> tuple[float, float, float]:
    """Transform 3D point ``(x, y, z, 1)`` by column-major 4x4 matrix ``m``."""
    x, y, z = float(p[0]), float(p[1]), float(p[2])
    return (
        m[0] * x + m[4] * y + m[8] * z + m[12],
        m[1] * x + m[5] * y + m[9] * z + m[13],
        m[2] * x + m[6] * y + m[10] * z + m[14],
    )


def _mat4_avg_scale(m: Sequence[float]) -> float:
    """Average linear scale factor of a 4x4 transform matrix."""
    s0 = _vec3_norm((m[0], m[1], m[2]))
    s1 = _vec3_norm((m[4], m[5], m[6]))
    s2 = _vec3_norm((m[8], m[9], m[10]))
    avg = (s0 + s1 + s2) / 3.0
    return avg if avg > _VECTOR_EPS else 1.0


# ---------------------------------------------------------------------------
# glTF validation, hierarchy, and buffer/accessor decoding
# ---------------------------------------------------------------------------


def _node_local_matrix(node: Mapping[str, Any], node_idx: int) -> list[float]:
    if "matrix" in node:
        mat = node["matrix"]
        if (
            not isinstance(mat, list)
            or len(mat) != 16
            or not all(_is_number(v) for v in mat)
        ):
            raise AnnotateInputError(
                f"Invalid glTF input: nodes[{node_idx}].matrix must be 16 finite numbers."
            )
        return [float(v) for v in mat]
    t = node.get("translation", [0.0, 0.0, 0.0])
    r = node.get("rotation", [0.0, 0.0, 0.0, 1.0])
    s = node.get("scale", [1.0, 1.0, 1.0])
    if not isinstance(t, list) or len(t) != 3 or not all(_is_number(v) for v in t):
        raise AnnotateInputError(
            f"Invalid glTF input: nodes[{node_idx}].translation must be 3 finite numbers."
        )
    if not isinstance(r, list) or len(r) != 4 or not all(_is_number(v) for v in r):
        raise AnnotateInputError(
            f"Invalid glTF input: nodes[{node_idx}].rotation must be 4 finite numbers."
        )
    if not isinstance(s, list) or len(s) != 3 or not all(_is_number(v) for v in s):
        raise AnnotateInputError(
            f"Invalid glTF input: nodes[{node_idx}].scale must be 3 finite numbers."
        )
    return _mat4_from_trs(t, r, s)


def validate_gltf(gltf: Any) -> None:
    """Validate basic glTF 2.0 JSON dictionary structure."""
    if not isinstance(gltf, Mapping):
        raise AnnotateInputError(
            f"Invalid glTF input: expected a JSON object (dict), got {type(gltf).__name__}."
        )
    asset = gltf.get("asset")
    if not isinstance(asset, Mapping):
        raise AnnotateInputError(
            "Invalid glTF input: missing required 'asset' object."
        )
    version = asset.get("version")
    if not isinstance(version, str) or not version.startswith("2."):
        raise AnnotateInputError(
            f"Invalid glTF input: asset.version must be a glTF 2.x string, got {version!r}."
        )
    nodes = gltf.get("nodes")
    if not isinstance(nodes, list):
        raise AnnotateInputError(
            "Invalid glTF input: 'nodes' must be a list."
        )
    for idx, node in enumerate(nodes):
        if not isinstance(node, Mapping):
            raise AnnotateInputError(
                f"Invalid glTF input: nodes[{idx}] must be an object."
            )
    for key in ("meshes", "skins", "accessors", "bufferViews", "buffers"):
        if key in gltf:
            val = gltf[key]
            if not isinstance(val, list) or not all(
                isinstance(x, Mapping) for x in val
            ):
                raise AnnotateInputError(
                    f"Invalid glTF input: '{key}' must be a list of objects."
                )
    if "extensions" in gltf and not isinstance(gltf["extensions"], Mapping):
        raise AnnotateInputError(
            "Invalid glTF input: 'extensions' must be an object."
        )


def _build_node_hierarchy(
    nodes: Sequence[Mapping[str, Any]],
) -> tuple[dict[int, int], dict[int, list[int]]]:
    """Build ``(parent_map, children_map)`` and verify acyclicity."""
    parent_map: dict[int, int] = {}
    children_map: dict[int, list[int]] = {i: [] for i in range(len(nodes))}
    n_count = len(nodes)
    for idx, node in enumerate(nodes):
        children = node.get("children", [])
        if children is None:
            continue
        if not isinstance(children, list):
            raise AnnotateInputError(
                f"Invalid glTF input: nodes[{idx}].children must be a list."
            )
        for child_idx in children:
            if not _is_int(child_idx) or not (0 <= child_idx < n_count):
                raise AnnotateInputError(
                    f"Invalid glTF input: nodes[{idx}].children contains invalid index {child_idx!r}."
                )
            if child_idx in parent_map:
                raise AnnotateInputError(
                    f"Invalid glTF input: node {child_idx} has multiple parents "
                    f"({parent_map[child_idx]} and {idx})."
                )
            parent_map[child_idx] = idx
            children_map[idx].append(child_idx)

    state = [0] * n_count
    for start in range(n_count):
        if state[start] != 0:
            continue
        cur: int | None = start
        trail: list[int] = []
        while cur is not None and state[cur] == 0:
            state[cur] = 1
            trail.append(cur)
            cur = parent_map.get(cur)
        if cur is not None and state[cur] == 1:
            raise AnnotateInputError(
                f"Invalid glTF input: node hierarchy contains a cycle involving node {cur}."
            )
        for t_idx in trail:
            state[t_idx] = 2

    return parent_map, children_map


def _compute_world_matrices(
    nodes: Sequence[Mapping[str, Any]],
    parent_map: Mapping[int, int],
) -> list[list[float]]:
    world: list[list[float] | None] = [None] * len(nodes)

    def resolve(idx: int) -> list[float]:
        cached = world[idx]
        if cached is not None:
            return cached
        local = _node_local_matrix(nodes[idx], idx)
        parent = parent_map.get(idx)
        mat = local if parent is None else _mat4_mul(resolve(parent), local)
        world[idx] = mat
        return mat

    return [resolve(i) for i in range(len(nodes))]


def _collect_subtree(root_idx: int, children_map: Mapping[int, Sequence[int]]) -> list[int]:
    """Return sorted node indices in the subtree rooted at ``root_idx`` (inclusive)."""
    visited: set[int] = set()
    stack = [root_idx]
    while stack:
        cur = stack.pop()
        if cur in visited:
            continue
        visited.add(cur)
        for ch in children_map.get(cur, ()):
            if ch not in visited:
                stack.append(ch)
    return sorted(visited)


def _decode_buffers(gltf: Mapping[str, Any]) -> list[bytes | None]:
    """Decode embedded base64 data URI buffers if present.

    For GLB-origin glTF dicts where ``buffers[idx]`` omits ``uri`` (embedded
    binary BIN chunk held opaquely by ``glb_io``), records ``None`` for that
    buffer slot after validating ``byteLength`` so JSON-level annotation can
    proceed using hierarchy and bone-length fallbacks without touching binary
    data.
    """
    buffers = gltf.get("buffers")
    if buffers is None:
        return []
    decoded: list[bytes | None] = []
    for idx, buf in enumerate(buffers):
        byte_length = buf.get("byteLength")
        if not _is_int(byte_length) or byte_length < 0:
            raise AnnotateInputError(
                f"Invalid glTF input: buffers[{idx}].byteLength must be a non-negative integer."
            )
        if "uri" not in buf or buf.get("uri") is None:
            decoded.append(None)
            continue
        uri = buf.get("uri")
        if not isinstance(uri, str) or not uri:
            raise AnnotateInputError(
                f"Invalid glTF input: buffers[{idx}].uri must be a non-empty data URI string."
            )
        if not uri.startswith("data:"):
            raise AnnotateInputError(
                f"Invalid glTF input: buffers[{idx}].uri '{uri}' is an external URI; "
                "only embedded base64 data URIs or GLB embedded binary chunks are supported."
            )
        comma = uri.find(",")
        if comma < 0:
            raise AnnotateInputError(
                f"Invalid glTF input: buffers[{idx}].uri is not a valid data URI."
            )
        header = uri[5:comma]
        payload = uri[comma + 1 :]
        if ";base64" not in header.lower():
            raise AnnotateInputError(
                f"Invalid glTF input: buffers[{idx}].uri must be base64-encoded."
            )
        try:
            raw = base64.b64decode(payload, validate=True)
        except Exception as exc:
            raise AnnotateInputError(
                f"Invalid glTF input: buffers[{idx}].uri contains invalid base64: {exc}"
            ) from exc

        if len(raw) < byte_length:
            raise AnnotateInputError(
                f"Invalid glTF input: buffers[{idx}] decoded length ({len(raw)}) "
                f"is smaller than declared byteLength ({byte_length})."
            )
        decoded.append(raw[:byte_length])
    return decoded


def _dequantize_component(
    value: int | float,
    component_type: int,
    normalized: bool,
) -> float:
    if not normalized or component_type == COMPONENT_FLOAT:
        return float(value)
    if component_type == COMPONENT_UNSIGNED_BYTE:
        return float(value) / 255.0
    if component_type == COMPONENT_UNSIGNED_SHORT:
        return float(value) / 65535.0
    if component_type == COMPONENT_BYTE:
        return max(float(value) / 127.0, -1.0)
    if component_type == COMPONENT_SHORT:
        return max(float(value) / 32767.0, -1.0)
    return float(value)


def _read_accessor(
    gltf: Mapping[str, Any],
    accessor_idx: int,
    decoded_buffers: Sequence[bytes | None],
    *,
    expected_types: frozenset[str] | None = None,
    allowed_components: frozenset[int] | None = None,
    force_normalize_int: bool = False,
) -> list[tuple[float | int, ...]] | None:
    """Decode a glTF accessor into a list of element tuples."""
    accessors = gltf.get("accessors")
    buffer_views = gltf.get("bufferViews")
    if (
        not isinstance(accessors, list)
        or not _is_int(accessor_idx)
        or not (0 <= accessor_idx < len(accessors))
    ):
        raise AnnotateInputError(
            f"Invalid glTF input: accessor index {accessor_idx!r} is out of range."
        )
    acc = accessors[accessor_idx]
    if "sparse" in acc and acc["sparse"] is not None:
        raise AnnotateInputError(
            f"Unsupported glTF input: accessors[{accessor_idx}] uses sparse encoding."
        )

    acc_type = acc.get("type")
    if acc_type not in _ACCESSOR_TYPE_COUNTS:
        raise AnnotateInputError(
            f"Invalid glTF input: accessors[{accessor_idx}].type {acc_type!r} is unsupported."
        )
    if expected_types is not None and acc_type not in expected_types:
        raise AnnotateInputError(
            f"Invalid glTF input: accessors[{accessor_idx}].type is {acc_type!r}, "
            f"expected one of {sorted(expected_types)}."
        )

    comp_type = acc.get("componentType")
    if comp_type not in _COMPONENT_STRUCT_FMT:
        raise AnnotateInputError(
            f"Invalid glTF input: accessors[{accessor_idx}].componentType {comp_type!r} is unsupported."
        )
    if allowed_components is not None and comp_type not in allowed_components:
        raise AnnotateInputError(
            f"Invalid glTF input: accessors[{accessor_idx}].componentType {comp_type!r} "
            f"is not allowed here (allowed: {sorted(allowed_components)})."
        )

    count = acc.get("count")
    if not _is_int(count) or count < 0:
        raise AnnotateInputError(
            f"Invalid glTF input: accessors[{accessor_idx}].count must be a non-negative integer."
        )

    bv_idx = acc.get("bufferView")
    if bv_idx is None:
        # Metadata-only accessor without a backing bufferView (e.g., buffer-less
        # editor descriptor JSON). Metadata was validated above; return None so
        # callers can degrade geometry-dependent items cleanly with a reason.
        return None
    if (
        not isinstance(buffer_views, list)
        or not _is_int(bv_idx)
        or not (0 <= bv_idx < len(buffer_views))
    ):
        raise AnnotateInputError(
            f"Invalid glTF input: accessors[{accessor_idx}].bufferView {bv_idx!r} is invalid or missing."
        )
    bv = buffer_views[bv_idx]
    buf_idx = bv.get("buffer")
    if not _is_int(buf_idx) or not (0 <= buf_idx < len(decoded_buffers)):
        raise AnnotateInputError(
            f"Invalid glTF input: bufferViews[{bv_idx}].buffer {buf_idx!r} is out of range."
        )
    raw = decoded_buffers[buf_idx]

    bv_offset = bv.get("byteOffset", 0)
    bv_length = bv.get("byteLength")
    if not _is_int(bv_offset) or bv_offset < 0:
        raise AnnotateInputError(
            f"Invalid glTF input: bufferViews[{bv_idx}].byteOffset must be a non-negative integer."
        )
    if not _is_int(bv_length) or bv_length < 0:
        raise AnnotateInputError(
            f"Invalid glTF input: bufferViews[{bv_idx}].byteLength must be a non-negative integer."
        )
    declared_buf_len = (
        len(raw)
        if raw is not None
        else int(gltf["buffers"][buf_idx]["byteLength"])
    )
    if bv_offset + bv_length > declared_buf_len:
        raise AnnotateInputError(
            f"Invalid glTF input: bufferViews[{bv_idx}] exceeds buffer {buf_idx} length."
        )

    acc_offset = acc.get("byteOffset", 0)
    if not _is_int(acc_offset) or acc_offset < 0:
        raise AnnotateInputError(
            f"Invalid glTF input: accessors[{accessor_idx}].byteOffset must be a non-negative integer."
        )

    fmt_char, comp_size = _COMPONENT_STRUCT_FMT[comp_type]
    num_comp = _ACCESSOR_TYPE_COUNTS[acc_type]
    elem_size = comp_size * num_comp
    stride = bv.get("byteStride", elem_size)
    if not _is_int(stride) or stride < elem_size:
        raise AnnotateInputError(
            f"Invalid glTF input: bufferViews[{bv_idx}].byteStride ({stride!r}) "
            f"is smaller than element size ({elem_size})."
        )

    if count > 0:
        last_end = acc_offset + (count - 1) * stride + elem_size
        if last_end > bv_length:
            raise AnnotateInputError(
                f"Invalid glTF input: accessors[{accessor_idx}] exceeds bufferViews[{bv_idx}].byteLength."
            )

    if raw is None:
        return None

    normalized = bool(acc.get("normalized", False)) or (
        force_normalize_int and comp_type != COMPONENT_FLOAT
    )
    unpack_fmt = f"<{num_comp}{fmt_char}"
    base_pos = bv_offset + acc_offset

    out: list[tuple[float | int, ...]] = []
    for i in range(count):
        vals = struct.unpack_from(unpack_fmt, raw, base_pos + i * stride)
        if comp_type == COMPONENT_FLOAT:
            if not all(math.isfinite(float(v)) for v in vals):
                raise AnnotateInputError(
                    f"Invalid glTF input: accessors[{accessor_idx}] contains non-finite float at index {i}."
                )
            out.append(tuple(float(v) for v in vals))
        elif normalized:
            out.append(tuple(_dequantize_component(v, comp_type, True) for v in vals))
        else:
            out.append(tuple(int(v) for v in vals))
    return out


# ---------------------------------------------------------------------------
# Humanoid bone resolution
# ---------------------------------------------------------------------------


def _resolve_humanoid_bones(
    gltf: Mapping[str, Any],
    nodes: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, int], dict[int, str], list[str]]:
    """Resolve canonical VRM 1.0 humanoid bone names to node indices.

    Resolution priority:
    1. ``extensions.VRMC_vrm.humanoid.humanBones`` (VRM 1.0)
    2. ``extensions.VRM.humanoid.humanBones`` (VRM 0.x)
    3. Node name alias matching (for bare glTF inputs)

    Returns ``(bone_to_node, node_to_bone, sources_used)``.
    """
    n_count = len(nodes)
    bone_to_node: dict[str, int] = {}
    sources_used: list[str] = []

    exts = gltf.get("extensions")
    if isinstance(exts, Mapping):
        vrm1 = exts.get(VRM_EXTENSION_NAME)
        if isinstance(vrm1, Mapping):
            humanoid = vrm1.get("humanoid")
            if isinstance(humanoid, Mapping):
                hb = humanoid.get("humanBones")
                if isinstance(hb, Mapping):
                    added = False
                    for b_name, entry in hb.items():
                        if isinstance(entry, Mapping):
                            n_idx = entry.get("node")
                            if _is_int(n_idx) and 0 <= int(n_idx) < n_count:
                                bone_to_node[str(b_name)] = int(n_idx)
                                added = True
                    if added:
                        sources_used.append(VRM_EXTENSION_NAME)

        vrm0 = exts.get("VRM")
        if isinstance(vrm0, Mapping):
            humanoid0 = vrm0.get("humanoid")
            if isinstance(humanoid0, Mapping):
                hb0 = humanoid0.get("humanBones")
                if isinstance(hb0, list):
                    added = False
                    for entry in hb0:
                        if not isinstance(entry, Mapping):
                            continue
                        b_name = entry.get("bone")
                        n_idx = entry.get("node")
                        if (
                            isinstance(b_name, str)
                            and b_name not in bone_to_node
                            and _is_int(n_idx)
                            and 0 <= int(n_idx) < n_count
                        ):
                            bone_to_node[b_name] = int(n_idx)
                            added = True
                    if added:
                        sources_used.append("VRM")

    # Fallback: normalized node name alias matching for any still-missing bones
    alias_to_bone: dict[str, str] = {}
    for canonical, aliases in _HUMANOID_BONE_ALIASES.items():
        for alias in aliases:
            alias_to_bone[alias] = canonical

    used_nodes = set(bone_to_node.values())
    alias_added = False
    for n_idx, node in enumerate(nodes):
        if n_idx in used_nodes:
            continue
        raw_name = node.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            continue
        norm = _normalize_bone_name(raw_name)
        canonical = alias_to_bone.get(norm)
        if canonical is not None and canonical not in bone_to_node:
            bone_to_node[canonical] = n_idx
            used_nodes.add(n_idx)
            alias_added = True
    if alias_added:
        sources_used.append("node_name_alias")

    node_to_bone: dict[int, str] = {n_idx: b_name for b_name, n_idx in bone_to_node.items()}
    return bone_to_node, node_to_bone, sources_used


# ---------------------------------------------------------------------------
# Skin & vertex data extraction
# ---------------------------------------------------------------------------


def _decode_skins(
    gltf: Mapping[str, Any],
    decoded_buffers: Sequence[bytes | None],
    node_count: int,
) -> list[tuple[list[int], list[list[float]] | None]]:
    """Decode all skins into ``(joints, inverse_bind_matrices_or_none)``."""
    skins = gltf.get("skins", [])
    result: list[tuple[list[int], list[list[float]] | None]] = []
    for s_idx, skin in enumerate(skins):
        joints_raw = skin.get("joints")
        if not isinstance(joints_raw, list) or not all(
            _is_int(j) and 0 <= int(j) < node_count for j in joints_raw
        ):
            raise AnnotateInputError(
                f"Invalid glTF input: skins[{s_idx}].joints must be a list of valid node indices."
            )
        joints = [int(j) for j in joints_raw]
        ibm_idx = skin.get("inverseBindMatrices")
        ibms: list[list[float]] | None = None
        if ibm_idx is not None:
            raw_ibms = _read_accessor(
                gltf,
                ibm_idx,
                decoded_buffers,
                expected_types=frozenset({"MAT4"}),
                allowed_components=frozenset({COMPONENT_FLOAT}),
            )
            if raw_ibms is not None:
                if len(raw_ibms) != len(joints):
                    raise AnnotateInputError(
                        f"Invalid glTF input: skins[{s_idx}].inverseBindMatrices count "
                        f"({len(raw_ibms)}) does not match joints count ({len(joints)})."
                    )
                ibms = [[float(v) for v in mat] for mat in raw_ibms]
        result.append((joints, ibms))
    return result


def _primitive_weight_sets(
    gltf: Mapping[str, Any],
    prim: Mapping[str, Any],
    decoded_buffers: Sequence[bytes | None],
    *,
    missing_weight_accessors: set[int] | None = None,
) -> tuple[
    list[tuple[float, float, float]] | None,
    list[tuple[list[tuple[int, int, int, int]], list[tuple[float, float, float, float]]]],
]:
    """Read ``(positions_or_none, [(joints_set, weights_set), ...])`` for a primitive."""
    attrs = prim.get("attributes")
    if not isinstance(attrs, Mapping):
        return None, []

    positions: list[tuple[float, float, float]] | None = None
    if "POSITION" in attrs:
        pos_raw = _read_accessor(
            gltf,
            attrs["POSITION"],
            decoded_buffers,
            expected_types=frozenset({"VEC3"}),
            allowed_components=frozenset({COMPONENT_FLOAT}),
        )
        if pos_raw is not None:
            positions = [(float(p[0]), float(p[1]), float(p[2])) for p in pos_raw]

    joint_accs: dict[int, int] = {}
    weight_accs: dict[int, int] = {}
    for attr_name, acc_idx in attrs.items():
        if not isinstance(attr_name, str):
            continue
        if attr_name.startswith("JOINTS_"):
            suffix = attr_name[7:]
            if suffix.isdigit():
                joint_accs[int(suffix)] = acc_idx
        elif attr_name.startswith("WEIGHTS_"):
            suffix = attr_name[8:]
            if suffix.isdigit():
                weight_accs[int(suffix)] = acc_idx

    common_sets = sorted(set(joint_accs.keys()) & set(weight_accs.keys()))
    jw_pairs: list[
        tuple[list[tuple[int, int, int, int]], list[tuple[float, float, float, float]]]
    ] = []
    for set_id in common_sets:
        j_acc_idx = joint_accs[set_id]
        w_acc_idx = weight_accs[set_id]
        j_raw = _read_accessor(
            gltf,
            j_acc_idx,
            decoded_buffers,
            expected_types=frozenset({"VEC4"}),
            allowed_components=frozenset(
                {COMPONENT_UNSIGNED_BYTE, COMPONENT_UNSIGNED_SHORT}
            ),
        )
        w_raw = _read_accessor(
            gltf,
            w_acc_idx,
            decoded_buffers,
            expected_types=frozenset({"VEC4"}),
            allowed_components=frozenset(
                {COMPONENT_FLOAT, COMPONENT_UNSIGNED_BYTE, COMPONENT_UNSIGNED_SHORT}
            ),
            force_normalize_int=True,
        )
        if j_raw is None or w_raw is None:
            if missing_weight_accessors is not None:
                if j_raw is None and _is_int(j_acc_idx):
                    missing_weight_accessors.add(int(j_acc_idx))
                if w_raw is None and _is_int(w_acc_idx):
                    missing_weight_accessors.add(int(w_acc_idx))
            continue
        if len(j_raw) != len(w_raw):
            raise AnnotateInputError(
                f"Invalid glTF input: JOINTS_{set_id} count ({len(j_raw)}) "
                f"does not match WEIGHTS_{set_id} count ({len(w_raw)})."
            )
        if positions is not None and len(positions) != len(j_raw):
            raise AnnotateInputError(
                f"Invalid glTF input: POSITION count ({len(positions)}) "
                f"does not match JOINTS_{set_id} count ({len(j_raw)})."
            )
        j_list = [(int(r[0]), int(r[1]), int(r[2]), int(r[3])) for r in j_raw]
        w_list = [
            (float(r[0]), float(r[1]), float(r[2]), float(r[3])) for r in w_raw
        ]
        jw_pairs.append((j_list, w_list))

    return positions, jw_pairs


def _find_nearest_bone_ancestor(
    node_idx: int,
    parent_map: Mapping[int, int],
    bone_nodes: set[int],
) -> int | None:
    cur: int | None = node_idx
    while cur is not None:
        if cur in bone_nodes:
            return cur
        cur = parent_map.get(cur)
    return None


def _match_fp_only_pattern(
    names: Sequence[str],
    patterns: Sequence[str],
) -> str | None:
    """Return the first matching firstPersonOnly name pattern, or ``None``."""
    lowered_names = [n.lower() for n in names if isinstance(n, str) and n]
    for pat in patterns:
        pat_low = pat.lower()
        for name in lowered_names:
            if pat_low in name:
                return pat
    return None


# ---------------------------------------------------------------------------
# (1) VRMC_vrm firstPerson meshAnnotations generation
# ---------------------------------------------------------------------------


def _compute_mesh_head_dominance(
    gltf: Mapping[str, Any],
    *,
    node_idx: int,
    mesh_idx: int,
    skin_idx: int | None,
    skins_decoded: Sequence[tuple[list[int], list[list[float]] | None]],
    decoded_buffers: Sequence[bytes | None],
    nodes: Sequence[Mapping[str, Any]],
    parent_map: Mapping[int, int],
    head_subtree_set: set[int],
    all_bone_nodes: set[int],
    node_to_bone: Mapping[int, str],
    weight_eps: float,
) -> dict[str, Any]:
    """Measure head-bone weight dominance and top bone contributions for one mesh node."""
    meshes = gltf.get("meshes", [])
    mesh = meshes[mesh_idx]
    primitives = mesh.get("primitives", [])
    if not isinstance(primitives, list):
        raise AnnotateInputError(
            f"Invalid glTF input: meshes[{mesh_idx}].primitives must be a list."
        )

    if skin_idx is not None:
        if not _is_int(skin_idx) or not (0 <= int(skin_idx) < len(skins_decoded)):
            raise AnnotateInputError(
                f"Invalid glTF input: nodes[{node_idx}].skin {skin_idx!r} is out of range."
            )
        skin_joints, _ = skins_decoded[int(skin_idx)]
        total_vertices = 0
        weighted_vertices = 0
        head_dominant_vertices = 0
        total_weight_sum = 0.0
        head_weight_sum = 0.0
        weight_by_node: dict[int, float] = {}
        missing_weight_accessors: set[int] = set()

        for p_idx, prim in enumerate(primitives):
            if not isinstance(prim, Mapping):
                raise AnnotateInputError(
                    f"Invalid glTF input: meshes[{mesh_idx}].primitives[{p_idx}] must be an object."
                )
            positions, jw_pairs = _primitive_weight_sets(
                gltf,
                prim,
                decoded_buffers,
                missing_weight_accessors=missing_weight_accessors,
            )
            if not jw_pairs:
                if positions is not None:
                    total_vertices += len(positions)
                else:
                    total_vertices += _count_mesh_vertices(gltf, [prim], decoded_buffers)
                continue
            v_count = len(jw_pairs[0][0])
            total_vertices += v_count
            for v_i in range(v_count):
                v_total = 0.0
                v_head = 0.0
                for j_list, w_list in jw_pairs:
                    j4 = j_list[v_i]
                    w4 = w_list[v_i]
                    for k in range(4):
                        w = w4[k]
                        if w <= weight_eps:
                            continue
                        j_slot = j4[k]
                        if not (0 <= j_slot < len(skin_joints)):
                            raise AnnotateInputError(
                                f"Invalid glTF input: meshes[{mesh_idx}].primitives[{p_idx}] "
                                f"vertex {v_i} references out-of-range joint slot {j_slot} "
                                f"(skin has {len(skin_joints)} joints)."
                            )
                        bone_node = skin_joints[j_slot]
                        v_total += w
                        weight_by_node[bone_node] = weight_by_node.get(bone_node, 0.0) + w
                        if bone_node in head_subtree_set:
                            v_head += w
                if v_total > weight_eps:
                    weighted_vertices += 1
                    total_weight_sum += v_total
                    head_weight_sum += v_head
                    if (v_head / v_total) >= 0.5:
                        head_dominant_vertices += 1

        if missing_weight_accessors:
            return {
                "method": "missing_buffer_data",
                "head_weight_ratio": None,
                "head_dominant_vertex_ratio": None,
                "total_vertices": total_vertices,
                "weighted_vertices": weighted_vertices,
                "head_weight_sum": 0.0,
                "total_weight_sum": 0.0,
                "top_bone_weights": [],
                "buffer_data_available": False,
                "missing_buffer_accessors": sorted(missing_weight_accessors),
                "detail": (
                    "Skin weight accessors have no backing buffer data; "
                    "head-bone weight dominance cannot be computed."
                ),
            }

        if total_weight_sum <= weight_eps:
            return {
                "method": "insufficient_data",
                "head_weight_ratio": None,
                "head_dominant_vertex_ratio": None,
                "total_vertices": total_vertices,
                "weighted_vertices": weighted_vertices,
                "head_weight_sum": 0.0,
                "total_weight_sum": 0.0,
                "top_bone_weights": [],
            }

        head_ratio = head_weight_sum / total_weight_sum
        head_v_ratio = (
            head_dominant_vertices / weighted_vertices if weighted_vertices > 0 else 0.0
        )
        top_bones_sorted = sorted(
            weight_by_node.items(), key=lambda kv: (-kv[1], kv[0])
        )[:5]
        top_bone_weights = [
            {
                "node": b_node,
                "node_name": nodes[b_node].get("name", f"node_{b_node}"),
                "humanoid_bone": node_to_bone.get(b_node),
                "weight_ratio": _round_float(w_sum / total_weight_sum),
            }
            for b_node, w_sum in top_bones_sorted
        ]
        return {
            "method": "skin_weights",
            "head_weight_ratio": _round_float(head_ratio),
            "head_dominant_vertex_ratio": _round_float(head_v_ratio),
            "total_vertices": total_vertices,
            "weighted_vertices": weighted_vertices,
            "head_weight_sum": _round_float(head_weight_sum),
            "total_weight_sum": _round_float(total_weight_sum),
            "top_bone_weights": top_bone_weights,
        }

    # Unskinned (rigidly parented) mesh node: infer from skeleton ancestor hierarchy
    if any(
        cur in head_subtree_set
        for cur in _iter_ancestors(node_idx, parent_map)
    ):
        ancestors = _iter_ancestors(node_idx, parent_map)
        head_anc = next(
            (cur for cur in ancestors if cur in head_subtree_set and cur in all_bone_nodes),
            next(cur for cur in ancestors if cur in head_subtree_set),
        )
        return {
            "method": "rigid_node_hierarchy",
            "head_weight_ratio": 1.0,
            "head_dominant_vertex_ratio": 1.0,
            "total_vertices": _count_mesh_vertices(gltf, primitives, decoded_buffers),
            "weighted_vertices": 0,
            "head_weight_sum": 0.0,
            "total_weight_sum": 0.0,
            "rigid_ancestor_node": head_anc,
            "top_bone_weights": [
                {
                    "node": head_anc,
                    "node_name": nodes[head_anc].get("name", f"node_{head_anc}"),
                    "humanoid_bone": node_to_bone.get(head_anc),
                    "weight_ratio": 1.0,
                }
            ],
        }

    bone_anc = _find_nearest_bone_ancestor(node_idx, parent_map, all_bone_nodes)
    if bone_anc is not None:
        return {
            "method": "rigid_node_hierarchy",
            "head_weight_ratio": 0.0,
            "head_dominant_vertex_ratio": 0.0,
            "total_vertices": _count_mesh_vertices(gltf, primitives, decoded_buffers),
            "weighted_vertices": 0,
            "head_weight_sum": 0.0,
            "total_weight_sum": 0.0,
            "rigid_ancestor_node": bone_anc,
            "top_bone_weights": [
                {
                    "node": bone_anc,
                    "node_name": nodes[bone_anc].get("name", f"node_{bone_anc}"),
                    "humanoid_bone": node_to_bone.get(bone_anc),
                    "weight_ratio": 1.0,
                }
            ],
        }

    return {
        "method": "insufficient_data",
        "head_weight_ratio": None,
        "head_dominant_vertex_ratio": None,
        "total_vertices": _count_mesh_vertices(gltf, primitives, decoded_buffers),
        "weighted_vertices": 0,
        "head_weight_sum": 0.0,
        "total_weight_sum": 0.0,
        "top_bone_weights": [],
    }


def _iter_ancestors(node_idx: int, parent_map: Mapping[int, int]) -> list[int]:
    chain: list[int] = []
    cur: int | None = node_idx
    while cur is not None:
        chain.append(cur)
        cur = parent_map.get(cur)
    return chain


def _count_mesh_vertices(
    gltf: Mapping[str, Any],
    primitives: Sequence[Mapping[str, Any]],
    decoded_buffers: Sequence[bytes | None],
) -> int:
    total = 0
    accessors = gltf.get("accessors", [])
    for prim in primitives:
        if not isinstance(prim, Mapping):
            continue
        attrs = prim.get("attributes")
        if isinstance(attrs, Mapping) and "POSITION" in attrs:
            pos_idx = attrs["POSITION"]
            if _is_int(pos_idx) and 0 <= int(pos_idx) < len(accessors):
                cnt = accessors[int(pos_idx)].get("count")
                if _is_int(cnt) and cnt >= 0:
                    total += int(cnt)
    return total


def _generate_first_person_annotations(
    result: dict[str, Any],
    *,
    fp_cfg: Mapping[str, Any],
    nodes: Sequence[Mapping[str, Any]],
    parent_map: Mapping[int, int],
    skins_decoded: Sequence[tuple[list[int], list[list[float]] | None]],
    decoded_buffers: Sequence[bytes | None],
    head_node: int | None,
    head_subtree_set: set[int],
    all_bone_nodes: set[int],
    node_to_bone: Mapping[int, str],
    warnings: list[str],
) -> dict[str, Any]:
    """Generate VRMC_vrm firstPerson meshAnnotations without overwriting existing entries."""
    meshes = result.get("meshes", [])
    mesh_count = len(meshes)

    # Discover existing annotations (VRM 1.0 by node index; VRM 0.x by mesh index)
    exts = result.get("extensions") if isinstance(result.get("extensions"), Mapping) else {}
    vrm1 = exts.get(VRM_EXTENSION_NAME) if isinstance(exts, Mapping) else None
    existing_vrm1_by_node: dict[int, str] = {}
    if isinstance(vrm1, Mapping):
        fp1 = vrm1.get("firstPerson")
        if isinstance(fp1, Mapping) and isinstance(fp1.get("meshAnnotations"), list):
            for entry in fp1["meshAnnotations"]:
                if isinstance(entry, Mapping) and _is_int(entry.get("node")):
                    existing_vrm1_by_node[int(entry["node"])] = str(
                        entry.get("type", "unknown")
                    )

    vrm0 = exts.get("VRM") if isinstance(exts, Mapping) else None
    existing_vrm0_by_mesh: dict[int, str] = {}
    if isinstance(vrm0, Mapping):
        fp0 = vrm0.get("firstPerson")
        if isinstance(fp0, Mapping) and isinstance(fp0.get("meshAnnotations"), list):
            for entry in fp0["meshAnnotations"]:
                if isinstance(entry, Mapping) and _is_int(entry.get("mesh")):
                    existing_vrm0_by_mesh[int(entry["mesh"])] = str(
                        entry.get("firstPersonFlag", "unknown")
                    )

    third_min = float(fp_cfg["head_dominance_third_person_min"])
    both_max = float(fp_cfg["head_dominance_both_max"])
    margin = float(fp_cfg["threshold_margin"])
    eff_third_min = third_min + margin
    eff_both_max = both_max - margin
    weight_eps = float(fp_cfg["weight_epsilon"])
    fp_only_patterns: list[str] = list(fp_cfg["first_person_only_name_patterns"])

    if head_node is None:
        warnings.append(
            "Head bone could not be resolved; unannotated meshes are marked as needs_confirmation."
        )

    referenced_meshes: set[int] = set()
    items: list[dict[str, Any]] = []
    new_annotations: list[dict[str, Any]] = []
    generated_by_type: dict[str, int] = {
        "thirdPersonOnly": 0,
        "both": 0,
        "firstPersonOnly": 0,
    }
    count_generated = 0
    count_existing = 0
    count_needs_confirm = 0

    for n_idx, node in enumerate(nodes):
        if "mesh" not in node or node["mesh"] is None:
            continue
        mesh_idx = node["mesh"]
        if not _is_int(mesh_idx) or not (0 <= int(mesh_idx) < mesh_count):
            raise AnnotateInputError(
                f"Invalid glTF input: nodes[{n_idx}].mesh {mesh_idx!r} is out of range."
            )
        mesh_idx = int(mesh_idx)
        referenced_meshes.add(mesh_idx)
        node_name = str(node.get("name", f"node_{n_idx}"))
        mesh_name = str(meshes[mesh_idx].get("name", f"mesh_{mesh_idx}"))
        skin_idx = node.get("skin")

        basis = _compute_mesh_head_dominance(
            result,
            node_idx=n_idx,
            mesh_idx=mesh_idx,
            skin_idx=skin_idx,
            skins_decoded=skins_decoded,
            decoded_buffers=decoded_buffers,
            nodes=nodes,
            parent_map=parent_map,
            head_subtree_set=head_subtree_set,
            all_bone_nodes=all_bone_nodes,
            node_to_bone=node_to_bone,
            weight_eps=weight_eps,
        )
        matched_pat = _match_fp_only_pattern((node_name, mesh_name), fp_only_patterns)
        basis["matched_fp_only_pattern"] = matched_pat

        # Preserve existing annotations verbatim
        if n_idx in existing_vrm1_by_node:
            existing_type = existing_vrm1_by_node[n_idx]
            count_existing += 1
            items.append(
                {
                    "node": n_idx,
                    "node_name": node_name,
                    "mesh": mesh_idx,
                    "mesh_name": mesh_name,
                    "status": "existing",
                    "status_label_ja": "既存あり",
                    "assigned_type": existing_type,
                    "existing_type": existing_type,
                    "reason": "already_annotated",
                    "basis": basis,
                }
            )
            continue

        if mesh_idx in existing_vrm0_by_mesh:
            existing_type = existing_vrm0_by_mesh[mesh_idx]
            count_existing += 1
            items.append(
                {
                    "node": n_idx,
                    "node_name": node_name,
                    "mesh": mesh_idx,
                    "mesh_name": mesh_name,
                    "status": "existing",
                    "status_label_ja": "既存あり",
                    "assigned_type": existing_type,
                    "existing_type": existing_type,
                    "reason": "already_annotated_vrm0",
                    "basis": basis,
                }
            )
            continue

        # Cannot determine dominance without head bone or weight/hierarchy data
        ratio = basis["head_weight_ratio"]
        if head_node is None:
            count_needs_confirm += 1
            items.append(
                {
                    "node": n_idx,
                    "node_name": node_name,
                    "mesh": mesh_idx,
                    "mesh_name": mesh_name,
                    "status": "needs_confirmation",
                    "status_label_ja": "要確認",
                    "assigned_type": None,
                    "existing_type": None,
                    "reason": "head_bone_not_found",
                    "basis": basis,
                }
            )
            continue

        if ratio is None:
            count_needs_confirm += 1
            fp_reason = (
                "missing_buffer_data"
                if basis.get("method") == "missing_buffer_data"
                else "no_skin_weights_or_bone_parent"
            )
            items.append(
                {
                    "node": n_idx,
                    "node_name": node_name,
                    "mesh": mesh_idx,
                    "mesh_name": mesh_name,
                    "status": "needs_confirmation",
                    "status_label_ja": "要確認",
                    "assigned_type": None,
                    "existing_type": None,
                    "reason": fp_reason,
                    "basis": basis,
                }
            )
            continue

        # Classify by head-bone weight dominance with near-threshold protection
        # Use small float epsilon to prevent IEEE-754 representation drift at exact boundaries
        eps = 1e-9
        if ratio >= eff_third_min - eps:
            if matched_pat is not None:
                count_needs_confirm += 1
                items.append(
                    {
                        "node": n_idx,
                        "node_name": node_name,
                        "mesh": mesh_idx,
                        "mesh_name": mesh_name,
                        "status": "needs_confirmation",
                        "status_label_ja": "要確認",
                        "assigned_type": None,
                        "existing_type": None,
                        "reason": "conflicting_name_and_head_dominance",
                        "basis": basis,
                    }
                )
            else:
                assigned = "thirdPersonOnly"
                count_generated += 1
                generated_by_type[assigned] += 1
                new_annotations.append({"node": n_idx, "type": assigned})
                items.append(
                    {
                        "node": n_idx,
                        "node_name": node_name,
                        "mesh": mesh_idx,
                        "mesh_name": mesh_name,
                        "status": "generated",
                        "status_label_ja": "自動付与",
                        "assigned_type": assigned,
                        "existing_type": None,
                        "reason": "head_weight_dominant",
                        "basis": basis,
                    }
                )
        elif ratio <= eff_both_max + eps:
            if matched_pat is not None:
                assigned = "firstPersonOnly"
                reason = "body_weight_dominant_with_fp_only_name"
            else:
                assigned = "both"
                reason = "non_head_weight_dominant"
            count_generated += 1
            generated_by_type[assigned] += 1
            new_annotations.append({"node": n_idx, "type": assigned})
            items.append(
                {
                    "node": n_idx,
                    "node_name": node_name,
                    "mesh": mesh_idx,
                    "mesh_name": mesh_name,
                    "status": "generated",
                    "status_label_ja": "自動付与",
                    "assigned_type": assigned,
                    "existing_type": None,
                    "reason": reason,
                    "basis": basis,
                }
            )
        else:
            near_third = abs(ratio - third_min) <= margin + eps
            near_both = abs(ratio - both_max) <= margin + eps
            if near_third and near_both:
                reason = "near_threshold"
            elif near_third:
                reason = "near_third_person_threshold"
            elif near_both:
                reason = "near_both_threshold"
            else:
                reason = "mixed_head_body_dominance"
            count_needs_confirm += 1
            items.append(
                {
                    "node": n_idx,
                    "node_name": node_name,
                    "mesh": mesh_idx,
                    "mesh_name": mesh_name,
                    "status": "needs_confirmation",
                    "status_label_ja": "要確認",
                    "assigned_type": None,
                    "existing_type": None,
                    "reason": reason,
                    "basis": basis,
                }
            )

    # Apply new annotations to result["extensions"]["VRMC_vrm"]["firstPerson"]["meshAnnotations"]
    if new_annotations:
        if not isinstance(result.get("extensions"), dict):
            result["extensions"] = {}
        ext_dict = result["extensions"]
        if not isinstance(ext_dict.get(VRM_EXTENSION_NAME), dict):
            ext_dict[VRM_EXTENSION_NAME] = {"specVersion": VRM_SPEC_VERSION}
        vrm_dict = ext_dict[VRM_EXTENSION_NAME]
        if "specVersion" not in vrm_dict:
            vrm_dict["specVersion"] = VRM_SPEC_VERSION
        if not isinstance(vrm_dict.get("firstPerson"), dict):
            vrm_dict["firstPerson"] = {}
        fp_dict = vrm_dict["firstPerson"]
        if not isinstance(fp_dict.get("meshAnnotations"), list):
            fp_dict["meshAnnotations"] = []
        fp_dict["meshAnnotations"].extend(new_annotations)
        _ensure_extension_used(result, VRM_EXTENSION_NAME)

    unreferenced_meshes = [
        {"mesh": m_idx, "mesh_name": str(meshes[m_idx].get("name", f"mesh_{m_idx}"))}
        for m_idx in range(mesh_count)
        if m_idx not in referenced_meshes
    ]

    return {
        "enabled": True,
        "thresholds_used": copy.deepcopy(dict(fp_cfg)),
        "items": items,
        "unreferenced_meshes": unreferenced_meshes,
        "summary": {
            "total_mesh_nodes": len(items),
            "generated": count_generated,
            "existing": count_existing,
            "needs_confirmation": count_needs_confirm,
            "generated_by_type": generated_by_type,
        },
    }


def _ensure_extension_used(gltf: dict[str, Any], ext_name: str) -> None:
    used = gltf.setdefault("extensionsUsed", [])
    if isinstance(used, list) and ext_name not in used:
        used.append(ext_name)


# ---------------------------------------------------------------------------
# (2) VRMC_springBone body colliders generation (torso / arm / leg)
# ---------------------------------------------------------------------------


def _collect_bone_local_vertices(
    gltf: Mapping[str, Any],
    *,
    target_bone_nodes: set[int],
    all_bone_nodes: set[int],
    nodes: Sequence[Mapping[str, Any]],
    parent_map: Mapping[int, int],
    world_matrices: Sequence[list[float]],
    world_inv_cache: dict[int, list[float]],
    skins_decoded: Sequence[tuple[list[int], list[list[float]] | None]],
    decoded_buffers: Sequence[bytes | None],
    min_bone_weight: float,
) -> dict[int, list[tuple[tuple[float, float, float], float]]]:
    """Collect ``(local_pos, weight)`` samples in each target bone's local space."""
    per_bone: dict[int, list[tuple[tuple[float, float, float], float]]] = {
        b: [] for b in target_bone_nodes
    }
    if not target_bone_nodes:
        return per_bone

    meshes = gltf.get("meshes", [])
    mesh_count = len(meshes)

    def get_world_inv(node_i: int) -> list[float]:
        inv = world_inv_cache.get(node_i)
        if inv is None:
            inv = _mat4_inverse(world_matrices[node_i])
            world_inv_cache[node_i] = inv
        return inv

    for n_idx, node in enumerate(nodes):
        if "mesh" not in node or node["mesh"] is None:
            continue
        mesh_idx = node["mesh"]
        if not _is_int(mesh_idx) or not (0 <= int(mesh_idx) < mesh_count):
            raise AnnotateInputError(
                f"Invalid glTF input: nodes[{n_idx}].mesh {mesh_idx!r} is out of range."
            )
        mesh = meshes[int(mesh_idx)]
        primitives = mesh.get("primitives", [])
        if not isinstance(primitives, list):
            continue

        skin_idx = node.get("skin")
        if skin_idx is not None:
            if not _is_int(skin_idx) or not (0 <= int(skin_idx) < len(skins_decoded)):
                raise AnnotateInputError(
                    f"Invalid glTF input: nodes[{n_idx}].skin {skin_idx!r} is out of range."
                )
            skin_joints, skin_ibms = skins_decoded[int(skin_idx)]
            bone_to_ibm: dict[int, list[float]] = {}
            if skin_ibms is not None:
                for j_slot, b_node in enumerate(skin_joints):
                    if b_node in target_bone_nodes and b_node not in bone_to_ibm:
                        bone_to_ibm[b_node] = skin_ibms[j_slot]

            relevant_skin_bones = set(skin_joints) & target_bone_nodes
            if not relevant_skin_bones:
                continue

            mesh_world = world_matrices[n_idx]
            for p_idx, prim in enumerate(primitives):
                if not isinstance(prim, Mapping):
                    continue
                positions, jw_pairs = _primitive_weight_sets(gltf, prim, decoded_buffers)
                if positions is None or not jw_pairs:
                    continue
                v_count = len(positions)
                for v_i in range(v_count):
                    bone_w: dict[int, float] = {}
                    for j_list, w_list in jw_pairs:
                        j4 = j_list[v_i]
                        w4 = w_list[v_i]
                        for k in range(4):
                            w = w4[k]
                            if w <= 0.0:
                                continue
                            j_slot = j4[k]
                            if not (0 <= j_slot < len(skin_joints)):
                                raise AnnotateInputError(
                                    f"Invalid glTF input: meshes[{mesh_idx}].primitives[{p_idx}] "
                                    f"vertex {v_i} references out-of-range joint slot {j_slot}."
                                )
                            b_node = skin_joints[j_slot]
                            if b_node in relevant_skin_bones:
                                bone_w[b_node] = bone_w.get(b_node, 0.0) + w
                    if not bone_w:
                        continue
                    pos = positions[v_i]
                    for b_node, w_sum in bone_w.items():
                        if w_sum < min_bone_weight:
                            continue
                        ibm = bone_to_ibm.get(b_node)
                        if ibm is not None:
                            p_local = _mat4_transform_point(ibm, pos)
                        else:
                            p_world = _mat4_transform_point(mesh_world, pos)
                            p_local = _mat4_transform_point(get_world_inv(b_node), p_world)
                        per_bone[b_node].append((p_local, w_sum))
        else:
            # Rigidly parented mesh node
            anc = _find_nearest_bone_ancestor(n_idx, parent_map, all_bone_nodes)
            if anc is None or anc not in target_bone_nodes:
                continue
            mesh_to_bone = _mat4_mul(get_world_inv(anc), world_matrices[n_idx])
            for prim in primitives:
                if not isinstance(prim, Mapping):
                    continue
                positions, _ = _primitive_weight_sets(gltf, prim, decoded_buffers)
                if positions is None:
                    continue
                for pos in positions:
                    per_bone[anc].append((_mat4_transform_point(mesh_to_bone, pos), 1.0))

    return per_bone


def _apply_radius_margin_and_clamp(
    raw_radius_m: float,
    part_cfg: Mapping[str, Any],
) -> tuple[float, float, bool]:
    """Apply configured multiplicative margin, additive padding, and clamp bounds."""
    margin_ratio = float(part_cfg["radius_margin_ratio"])
    padding_m = float(part_cfg["radius_padding_m"])
    min_r = float(part_cfg["min_radius_m"])
    max_r = float(part_cfg["max_radius_m"])
    unclamped = raw_radius_m * (1.0 + margin_ratio) + padding_m
    final_r = min(max(unclamped, min_r), max_r)
    clamped = abs(final_r - unclamped) > 1e-12
    return unclamped, final_r, clamped


def _estimate_capsule_collider(
    *,
    start_node: int,
    end_node: int,
    vertices_local: Sequence[tuple[tuple[float, float, float], float]],
    world_matrices: Sequence[list[float]],
    world_inv_cache: dict[int, list[float]],
    col_cfg: Mapping[str, Any],
    part_cfg: Mapping[str, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any], str]:
    """Estimate a VRM 1.0 capsule collider in ``start_node`` local space."""
    w_start = world_matrices[start_node]
    w_end = world_matrices[end_node]
    w_inv = world_inv_cache.get(start_node)
    if w_inv is None:
        w_inv = _mat4_inverse(w_start)
        world_inv_cache[start_node] = w_inv

    p_end_world = (w_end[12], w_end[13], w_end[14])
    b_local = _mat4_transform_point(w_inv, p_end_world)
    seg_len_local = _vec3_norm(b_local)
    node_scale = _mat4_avg_scale(w_start)
    seg_len_m = seg_len_local * node_scale
    min_seg_len_m = float(col_cfg["min_segment_length_m"])

    if seg_len_m < min_seg_len_m or seg_len_local <= _VECTOR_EPS:
        return (
            None,
            {
                "estimation_method": "zero_length_segment",
                "vertex_count_total_weighted": len(vertices_local),
                "vertex_count_used": 0,
                "segment_length_m": _round_float(seg_len_m),
                "min_segment_length_m": min_seg_len_m,
            },
            "zero_length_segment",
        )

    u_local = _vec3_scale(b_local, 1.0 / seg_len_local)
    axial_min = float(col_cfg["axial_min_ratio"])
    axial_max = float(col_cfg["axial_max_ratio"])
    min_v = int(col_cfg["min_vertex_count"])
    inset_ratio = float(col_cfg["capsule_end_inset_ratio"])
    pct = float(part_cfg["radius_percentile"])

    axial_filtered: list[tuple[tuple[float, float, float], float]] = []
    for p_loc, w in vertices_local:
        t = _vec3_dot(p_loc, u_local) / seg_len_local
        if axial_min <= t <= axial_max:
            axial_filtered.append((p_loc, w))

    if len(axial_filtered) >= min_v:
        used_verts = axial_filtered
        method = "vertex_radial_percentile"
    elif len(vertices_local) >= min_v:
        used_verts = list(vertices_local)
        method = "vertex_radial_percentile_unfiltered"
    else:
        used_verts = []
        method = "length_fallback"

    if used_verts:
        rad_vecs: list[tuple[tuple[float, float, float], float]] = []
        w_total = 0.0
        rx_sum = 0.0
        ry_sum = 0.0
        rz_sum = 0.0
        for p_loc, w in used_verts:
            s_proj = _vec3_dot(p_loc, u_local)
            r_vec = _vec3_sub(p_loc, _vec3_scale(u_local, s_proj))
            rad_vecs.append((r_vec, w))
            w_total += w
            rx_sum += r_vec[0] * w
            ry_sum += r_vec[1] * w
            rz_sum += r_vec[2] * w

        bar_r = (
            (rx_sum / w_total, ry_sum / w_total, rz_sum / w_total)
            if w_total > _VECTOR_EPS
            else (0.0, 0.0, 0.0)
        )
        rhos = [_vec3_norm(_vec3_sub(rv, bar_r)) for rv, _ in rad_vecs]
        raw_radius_local = _percentile(rhos, pct)
        raw_radius_m = raw_radius_local * node_scale
    else:
        bar_r = (0.0, 0.0, 0.0)
        raw_radius_m = seg_len_m * float(part_cfg["fallback_radius_length_ratio"])

    unclamped_m, final_m, clamped = _apply_radius_margin_and_clamp(raw_radius_m, part_cfg)
    final_local = final_m / node_scale

    offset_local = _vec3_add(bar_r, _vec3_scale(b_local, inset_ratio))
    tail_local = _vec3_add(bar_r, _vec3_scale(b_local, 1.0 - inset_ratio))

    collider = {
        "node": start_node,
        "shape": {
            "capsule": {
                "offset": _round_vec3(offset_local),
                "tail": _round_vec3(tail_local),
                "radius": _round_float(final_local),
            }
        },
    }
    basis = {
        "estimation_method": method,
        "vertex_count_total_weighted": len(vertices_local),
        "vertex_count_used": len(used_verts),
        "segment_length_m": _round_float(seg_len_m),
        "raw_radius_m": _round_float(raw_radius_m),
        "radius_percentile": pct,
        "radius_margin_ratio": float(part_cfg["radius_margin_ratio"]),
        "radius_padding_m": float(part_cfg["radius_padding_m"]),
        "unclamped_radius_m": _round_float(unclamped_m),
        "final_radius_m": _round_float(final_m),
        "clamped": clamped,
        "min_radius_m": float(part_cfg["min_radius_m"]),
        "max_radius_m": float(part_cfg["max_radius_m"]),
        "local_axis_offset": _round_vec3(bar_r),
        "capsule_end_inset_ratio": inset_ratio,
        "node_scale": _round_float(node_scale),
    }
    reason = (
        "estimated_from_vertices"
        if used_verts
        else "estimated_from_bone_length_fallback"
    )
    return collider, basis, reason


def _estimate_sphere_collider(
    *,
    start_node: int,
    ref_end_node: int | None,
    vertices_local: Sequence[tuple[tuple[float, float, float], float]],
    world_matrices: Sequence[list[float]],
    world_inv_cache: dict[int, list[float]],
    col_cfg: Mapping[str, Any],
    part_cfg: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], str]:
    """Estimate a VRM 1.0 sphere collider in ``start_node`` local space."""
    w_start = world_matrices[start_node]
    w_inv = world_inv_cache.get(start_node)
    if w_inv is None:
        w_inv = _mat4_inverse(w_start)
        world_inv_cache[start_node] = w_inv

    node_scale = _mat4_avg_scale(w_start)
    min_v = int(col_cfg["min_vertex_count"])
    pct = float(part_cfg["radius_percentile"])

    ref_seg_len_m: float | None = None
    ref_b_local = (0.0, 0.0, 0.0)
    if ref_end_node is not None:
        w_end = world_matrices[ref_end_node]
        ref_b_local = _mat4_transform_point(w_inv, (w_end[12], w_end[13], w_end[14]))
        ref_seg_len_m = _vec3_norm(ref_b_local) * node_scale

    if len(vertices_local) >= min_v:
        w_total = 0.0
        cx = 0.0
        cy = 0.0
        cz = 0.0
        for p_loc, w in vertices_local:
            w_total += w
            cx += p_loc[0] * w
            cy += p_loc[1] * w
            cz += p_loc[2] * w
        center_local = (
            (cx / w_total, cy / w_total, cz / w_total)
            if w_total > _VECTOR_EPS
            else (0.0, 0.0, 0.0)
        )
        dists = [_vec3_norm(_vec3_sub(p_loc, center_local)) for p_loc, _ in vertices_local]
        raw_radius_m = _percentile(dists, pct) * node_scale
        method = "vertex_radial_percentile"
        used_count = len(vertices_local)
        reason = "estimated_from_vertices"
    else:
        center_local = _vec3_scale(ref_b_local, 0.5) if ref_end_node is not None else (0.0, 0.0, 0.0)
        base_len_m = (
            ref_seg_len_m
            if (ref_seg_len_m is not None and ref_seg_len_m > float(col_cfg["min_segment_length_m"]))
            else 0.20
        )
        raw_radius_m = base_len_m * float(part_cfg["fallback_radius_length_ratio"])
        method = "length_fallback"
        used_count = 0
        reason = "estimated_from_bone_length_fallback"

    unclamped_m, final_m, clamped = _apply_radius_margin_and_clamp(raw_radius_m, part_cfg)
    final_local = final_m / node_scale

    collider = {
        "node": start_node,
        "shape": {
            "sphere": {
                "offset": _round_vec3(center_local),
                "radius": _round_float(final_local),
            }
        },
    }
    basis = {
        "estimation_method": method,
        "vertex_count_total_weighted": len(vertices_local),
        "vertex_count_used": used_count,
        "reference_segment_length_m": (
            _round_float(ref_seg_len_m) if ref_seg_len_m is not None else None
        ),
        "raw_radius_m": _round_float(raw_radius_m),
        "radius_percentile": pct,
        "radius_margin_ratio": float(part_cfg["radius_margin_ratio"]),
        "radius_padding_m": float(part_cfg["radius_padding_m"]),
        "unclamped_radius_m": _round_float(unclamped_m),
        "final_radius_m": _round_float(final_m),
        "clamped": clamped,
        "min_radius_m": float(part_cfg["min_radius_m"]),
        "max_radius_m": float(part_cfg["max_radius_m"]),
        "local_centroid_offset": _round_vec3(center_local),
        "node_scale": _round_float(node_scale),
    }
    return collider, basis, reason


def _estimate_capsule_collider_from_summary(
    *,
    bone_name: str,
    start_node: int,
    end_node: int,
    bone_summary: Mapping[str, Any],
    world_matrices: Sequence[list[float]],
    world_inv_cache: dict[int, list[float]],
    col_cfg: Mapping[str, Any],
    part_cfg: Mapping[str, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any], str]:
    """Estimate a VRM 1.0 capsule collider from a per-bone geometry summary entry."""
    w_start = world_matrices[start_node]
    w_end = world_matrices[end_node]
    w_inv = world_inv_cache.get(start_node)
    if w_inv is None:
        w_inv = _mat4_inverse(w_start)
        world_inv_cache[start_node] = w_inv

    p_end_world = (w_end[12], w_end[13], w_end[14])
    b_local = _mat4_transform_point(w_inv, p_end_world)
    seg_len_local = _vec3_norm(b_local)
    node_scale = _mat4_avg_scale(w_start)
    seg_len_m = seg_len_local * node_scale
    min_seg_len_m = float(col_cfg["min_segment_length_m"])
    summary_key = f"bones.{bone_name}"
    summary_v_count: int | None = bone_summary.get("vertex_count")

    if seg_len_m < min_seg_len_m or seg_len_local <= _VECTOR_EPS:
        return (
            None,
            {
                "estimation_method": "zero_length_segment",
                "buffer_data_available": False,
                "geometry_summary_key": summary_key,
                "vertex_count_total_weighted": summary_v_count or 0,
                "vertex_count_used": 0,
                "segment_length_m": _round_float(seg_len_m),
                "min_segment_length_m": min_seg_len_m,
            },
            "zero_length_segment",
        )

    min_v = int(col_cfg["min_vertex_count"])
    if summary_v_count is not None and summary_v_count < min_v:
        return (
            None,
            {
                "estimation_method": "insufficient_summary_vertices",
                "buffer_data_available": False,
                "geometry_summary_key": summary_key,
                "geometry_summary_fields_used": ["vertex_count"],
                "geometry_summary_values": {"vertex_count": summary_v_count},
                "vertex_count_total_weighted": summary_v_count,
                "vertex_count_used": 0,
                "min_vertex_count": min_v,
                "segment_length_m": _round_float(seg_len_m),
                "detail": (
                    f"Geometry summary entry '{summary_key}' reports "
                    f"vertex_count={summary_v_count}, below configured "
                    f"min_vertex_count={min_v}."
                ),
            },
            "insufficient_summary_vertices",
        )

    raw_radius_m = float(bone_summary["raw_radius_m"])
    has_local_offset = "local_offset" in bone_summary
    if has_local_offset:
        lo = bone_summary["local_offset"]
        bar_r = (float(lo[0]), float(lo[1]), float(lo[2]))
    else:
        bar_r = (0.0, 0.0, 0.0)

    fields_used: list[str] = ["raw_radius_m"]
    summary_values_used: dict[str, Any] = {
        "raw_radius_m": _round_float(raw_radius_m),
    }
    if has_local_offset:
        fields_used.append("local_offset")
        summary_values_used["local_offset"] = _round_vec3(bar_r)
    if summary_v_count is not None:
        fields_used.append("vertex_count")
        summary_values_used["vertex_count"] = summary_v_count

    inset_ratio = float(col_cfg["capsule_end_inset_ratio"])
    unclamped_m, final_m, clamped = _apply_radius_margin_and_clamp(raw_radius_m, part_cfg)
    final_local = final_m / node_scale

    offset_local = _vec3_add(bar_r, _vec3_scale(b_local, inset_ratio))
    tail_local = _vec3_add(bar_r, _vec3_scale(b_local, 1.0 - inset_ratio))

    collider = {
        "node": start_node,
        "shape": {
            "capsule": {
                "offset": _round_vec3(offset_local),
                "tail": _round_vec3(tail_local),
                "radius": _round_float(final_local),
            }
        },
    }
    basis = {
        "estimation_method": "geometry_summary",
        "buffer_data_available": False,
        "geometry_summary_key": summary_key,
        "geometry_summary_fields_used": fields_used,
        "geometry_summary_values": summary_values_used,
        "vertex_count_total_weighted": summary_v_count,
        "vertex_count_used": summary_v_count,
        "segment_length_m": _round_float(seg_len_m),
        "raw_radius_m": _round_float(raw_radius_m),
        "radius_margin_ratio": float(part_cfg["radius_margin_ratio"]),
        "radius_padding_m": float(part_cfg["radius_padding_m"]),
        "unclamped_radius_m": _round_float(unclamped_m),
        "final_radius_m": _round_float(final_m),
        "clamped": clamped,
        "min_radius_m": float(part_cfg["min_radius_m"]),
        "max_radius_m": float(part_cfg["max_radius_m"]),
        "local_axis_offset": _round_vec3(bar_r),
        "capsule_end_inset_ratio": inset_ratio,
        "node_scale": _round_float(node_scale),
    }
    return collider, basis, "estimated_from_geometry_summary"


def _estimate_sphere_collider_from_summary(
    *,
    bone_name: str,
    start_node: int,
    ref_end_node: int | None,
    bone_summary: Mapping[str, Any],
    world_matrices: Sequence[list[float]],
    world_inv_cache: dict[int, list[float]],
    col_cfg: Mapping[str, Any],
    part_cfg: Mapping[str, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any], str]:
    """Estimate a VRM 1.0 sphere collider from a per-bone geometry summary entry."""
    w_start = world_matrices[start_node]
    w_inv = world_inv_cache.get(start_node)
    if w_inv is None:
        w_inv = _mat4_inverse(w_start)
        world_inv_cache[start_node] = w_inv

    node_scale = _mat4_avg_scale(w_start)
    ref_seg_len_m: float | None = None
    if ref_end_node is not None:
        w_end = world_matrices[ref_end_node]
        ref_b_local = _mat4_transform_point(w_inv, (w_end[12], w_end[13], w_end[14]))
        ref_seg_len_m = _vec3_norm(ref_b_local) * node_scale

    summary_key = f"bones.{bone_name}"
    summary_v_count: int | None = bone_summary.get("vertex_count")
    min_v = int(col_cfg["min_vertex_count"])
    if summary_v_count is not None and summary_v_count < min_v:
        return (
            None,
            {
                "estimation_method": "insufficient_summary_vertices",
                "buffer_data_available": False,
                "geometry_summary_key": summary_key,
                "geometry_summary_fields_used": ["vertex_count"],
                "geometry_summary_values": {"vertex_count": summary_v_count},
                "vertex_count_total_weighted": summary_v_count,
                "vertex_count_used": 0,
                "min_vertex_count": min_v,
                "reference_segment_length_m": (
                    _round_float(ref_seg_len_m) if ref_seg_len_m is not None else None
                ),
                "detail": (
                    f"Geometry summary entry '{summary_key}' reports "
                    f"vertex_count={summary_v_count}, below configured "
                    f"min_vertex_count={min_v}."
                ),
            },
            "insufficient_summary_vertices",
        )

    raw_radius_m = float(bone_summary["raw_radius_m"])
    has_local_offset = "local_offset" in bone_summary
    if has_local_offset:
        lo = bone_summary["local_offset"]
        center_local = (float(lo[0]), float(lo[1]), float(lo[2]))
    else:
        center_local = (0.0, 0.0, 0.0)

    fields_used: list[str] = ["raw_radius_m"]
    summary_values_used: dict[str, Any] = {
        "raw_radius_m": _round_float(raw_radius_m),
    }
    if has_local_offset:
        fields_used.append("local_offset")
        summary_values_used["local_offset"] = _round_vec3(center_local)
    if summary_v_count is not None:
        fields_used.append("vertex_count")
        summary_values_used["vertex_count"] = summary_v_count

    unclamped_m, final_m, clamped = _apply_radius_margin_and_clamp(raw_radius_m, part_cfg)
    final_local = final_m / node_scale

    collider = {
        "node": start_node,
        "shape": {
            "sphere": {
                "offset": _round_vec3(center_local),
                "radius": _round_float(final_local),
            }
        },
    }
    basis = {
        "estimation_method": "geometry_summary",
        "buffer_data_available": False,
        "geometry_summary_key": summary_key,
        "geometry_summary_fields_used": fields_used,
        "geometry_summary_values": summary_values_used,
        "vertex_count_total_weighted": summary_v_count,
        "vertex_count_used": summary_v_count,
        "reference_segment_length_m": (
            _round_float(ref_seg_len_m) if ref_seg_len_m is not None else None
        ),
        "raw_radius_m": _round_float(raw_radius_m),
        "radius_margin_ratio": float(part_cfg["radius_margin_ratio"]),
        "radius_padding_m": float(part_cfg["radius_padding_m"]),
        "unclamped_radius_m": _round_float(unclamped_m),
        "final_radius_m": _round_float(final_m),
        "clamped": clamped,
        "min_radius_m": float(part_cfg["min_radius_m"]),
        "max_radius_m": float(part_cfg["max_radius_m"]),
        "local_centroid_offset": _round_vec3(center_local),
        "node_scale": _round_float(node_scale),
    }
    return collider, basis, "estimated_from_geometry_summary"


def _build_geometry_summary_report(
    geom_summary: Mapping[str, Any],
    geom_summary_source: str,
    usage_by_bone: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    bones_provided = sorted(geom_summary["bones"].keys())
    items: list[dict[str, Any]] = []
    used_count = 0
    unused_count = 0
    for bone_name in bones_provided:
        rec = usage_by_bone.get(bone_name)
        if rec is None:
            rec = {
                "bone": bone_name,
                "slot": _BONE_TO_COLLIDER_SLOT.get(bone_name),
                "status": "unused",
                "status_label_ja": "未使用",
                "reason": "not_evaluated",
                "collider_index": None,
                "fields_used": [],
                "values_used": {},
            }
        else:
            rec = dict(rec)
        if rec["status"] == "used":
            used_count += 1
        else:
            unused_count += 1
        items.append(rec)
    return {
        "schema_version": int(geom_summary["schema_version"]),
        "source": geom_summary_source,
        "description": geom_summary.get("description"),
        "bones_provided": bones_provided,
        "items": items,
        "summary": {
            "bones_provided": len(bones_provided),
            "bones_used": used_count,
            "bones_unused": unused_count,
            "colliders_generated_from_summary": used_count,
        },
    }


def _generate_spring_bone_colliders(
    result: dict[str, Any],
    *,
    col_cfg: Mapping[str, Any],
    nodes: Sequence[Mapping[str, Any]],
    parent_map: Mapping[int, int],
    world_matrices: Sequence[list[float]],
    skins_decoded: Sequence[tuple[list[int], list[list[float]] | None]],
    decoded_buffers: Sequence[bytes | None],
    bone_to_node: Mapping[str, int],
    all_bone_nodes: set[int],
    warnings: list[str],
    is_bufferless_input: bool = False,
    geometry_summary: Mapping[str, Any] | None = None,
    has_real_vertex_buffers: bool = True,
    summary_usage_out: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Generate VRMC_springBone body colliders without overwriting existing colliders."""
    exts = result.get("extensions") if isinstance(result.get("extensions"), Mapping) else {}
    sb_orig = exts.get(SPRING_BONE_EXTENSION_NAME) if isinstance(exts, Mapping) else None
    existing_colliders_list: list[Any] = (
        list(sb_orig["colliders"])
        if isinstance(sb_orig, Mapping) and isinstance(sb_orig.get("colliders"), list)
        else []
    )
    existing_by_node: dict[int, list[int]] = {}
    for c_idx, c_obj in enumerate(existing_colliders_list):
        if isinstance(c_obj, Mapping) and _is_int(c_obj.get("node")):
            existing_by_node.setdefault(int(c_obj["node"]), []).append(c_idx)

    # Also detect existing VRM 0.x secondaryAnimation colliderGroups so we do not duplicate them
    vrm0 = exts.get("VRM") if isinstance(exts, Mapping) else None
    existing_vrm0_nodes: set[int] = set()
    if isinstance(vrm0, Mapping):
        sec0 = vrm0.get("secondaryAnimation")
        if isinstance(sec0, Mapping) and isinstance(sec0.get("colliderGroups"), list):
            for cg in sec0["colliderGroups"]:
                if (
                    isinstance(cg, Mapping)
                    and _is_int(cg.get("node"))
                    and isinstance(cg.get("colliders"), list)
                    and len(cg["colliders"]) > 0
                ):
                    existing_vrm0_nodes.add(int(cg["node"]))

    # Determine which target bones need vertex collection
    target_bone_nodes: set[int] = set()
    for slot in _COLLIDER_SLOTS:
        b_node = bone_to_node.get(slot["bone"])
        if b_node is not None:
            target_bone_nodes.add(b_node)

    world_inv_cache: dict[int, list[float]] = {}
    bone_local_vertices = _collect_bone_local_vertices(
        result,
        target_bone_nodes=target_bone_nodes,
        all_bone_nodes=all_bone_nodes,
        nodes=nodes,
        parent_map=parent_map,
        world_matrices=world_matrices,
        world_inv_cache=world_inv_cache,
        skins_decoded=skins_decoded,
        decoded_buffers=decoded_buffers,
        min_bone_weight=float(col_cfg["min_bone_weight"]),
    )

    items: list[dict[str, Any]] = []
    new_colliders: list[dict[str, Any]] = []
    region_new_indices: dict[str, list[int]] = {}
    slot_nodes_seen: set[int] = set()

    base_collider_count = len(existing_colliders_list)
    count_generated = 0
    count_existing = 0
    count_skipped = 0
    bufferless_skipped_count = 0
    summary_skipped_count = 0
    generated_by_shape: dict[str, int] = {"capsule": 0, "sphere": 0}
    summary_bones: Mapping[str, Mapping[str, Any]] = (
        geometry_summary["bones"] if geometry_summary is not None else {}
    )

    def _record_summary_usage(
        b_name: str,
        s_name: str,
        status: str,
        reason: str,
        *,
        collider_index: int | None = None,
        fields_used: Sequence[str] = (),
        values_used: Mapping[str, Any] | None = None,
    ) -> None:
        if summary_usage_out is None or b_name not in summary_bones:
            return
        summary_usage_out[b_name] = {
            "bone": b_name,
            "slot": s_name,
            "status": status,
            "status_label_ja": "使用" if status == "used" else "未使用",
            "reason": reason,
            "collider_index": collider_index,
            "fields_used": list(fields_used),
            "values_used": copy.deepcopy(dict(values_used)) if values_used else {},
        }

    for slot in _COLLIDER_SLOTS:
        slot_name = str(slot["slot"])
        region = str(slot["region"])
        part_cat = str(slot["part_category"])
        shape_type = str(slot["shape_type"])
        bone_name = str(slot["bone"])
        part_cfg = col_cfg["parts"][part_cat]

        start_node = bone_to_node.get(bone_name)
        if start_node is None:
            _record_summary_usage(bone_name, slot_name, "unused", "bone_not_in_model")
            if slot.get("optional_if_bone_missing"):
                continue
            count_skipped += 1
            items.append(
                {
                    "slot": slot_name,
                    "region": region,
                    "part_category": part_cat,
                    "node": None,
                    "node_name": None,
                    "bone": bone_name,
                    "end_node": None,
                    "end_bone": None,
                    "shape_type": shape_type,
                    "status": "skipped",
                    "status_label_ja": "スキップ",
                    "collider_index": None,
                    "existing_collider_indices": [],
                    "collider": None,
                    "reason": "missing_start_bone",
                    "basis": {
                        "estimation_method": "missing_bone",
                        "missing_bones": [bone_name],
                    },
                }
            )
            continue

        slot_nodes_seen.add(start_node)
        start_node_name = str(nodes[start_node].get("name", f"node_{start_node}"))

        # Resolve end bone (required for capsule, optional reference for sphere)
        end_bone_name: str | None = None
        end_node: int | None = None
        for cand in slot["end_bone_candidates"]:
            cand_node = bone_to_node.get(cand)
            if cand_node is not None and cand_node != start_node:
                end_bone_name = cand
                end_node = cand_node
                break

        # Respect existing colliders on this bone node
        if start_node in existing_by_node or start_node in existing_vrm0_nodes:
            _record_summary_usage(bone_name, slot_name, "unused", "existing_collider")
            ex_indices = list(existing_by_node.get(start_node, []))
            ex_shapes = [
                copy.deepcopy(existing_colliders_list[i].get("shape"))
                for i in ex_indices
                if isinstance(existing_colliders_list[i], Mapping)
            ]
            count_existing += 1
            items.append(
                {
                    "slot": slot_name,
                    "region": region,
                    "part_category": part_cat,
                    "node": start_node,
                    "node_name": start_node_name,
                    "bone": bone_name,
                    "end_node": end_node,
                    "end_bone": end_bone_name,
                    "shape_type": shape_type,
                    "status": "existing",
                    "status_label_ja": "既存あり",
                    "collider_index": ex_indices[0] if ex_indices else None,
                    "existing_collider_indices": ex_indices,
                    "collider": (
                        copy.deepcopy(existing_colliders_list[ex_indices[0]])
                        if ex_indices
                        else None
                    ),
                    "reason": (
                        "already_has_collider"
                        if ex_indices
                        else "already_has_collider_vrm0"
                    ),
                    "basis": {
                        "estimation_method": "existing",
                        "existing_collider_count": len(ex_indices)
                        if ex_indices
                        else 1,
                        "existing_shapes": ex_shapes,
                    },
                }
            )
            continue

        verts = bone_local_vertices.get(start_node, [])
        if shape_type == "capsule" and end_node is None:
            _record_summary_usage(bone_name, slot_name, "unused", "missing_end_bone")
            count_skipped += 1
            items.append(
                {
                    "slot": slot_name,
                    "region": region,
                    "part_category": part_cat,
                    "node": start_node,
                    "node_name": start_node_name,
                    "bone": bone_name,
                    "end_node": None,
                    "end_bone": None,
                    "shape_type": shape_type,
                    "status": "skipped",
                    "status_label_ja": "スキップ",
                    "collider_index": None,
                    "existing_collider_indices": [],
                    "collider": None,
                    "reason": "missing_end_bone",
                    "basis": {
                        "estimation_method": "missing_bone",
                        "missing_end_bone_candidates": list(
                            slot["end_bone_candidates"]
                        ),
                    },
                }
            )
            continue

        used_geometry_summary = False
        if not has_real_vertex_buffers and geometry_summary is not None:
            bone_summary = summary_bones.get(bone_name)
            if bone_summary is None:
                count_skipped += 1
                bufferless_skipped_count += 1
                items.append(
                    {
                        "slot": slot_name,
                        "region": region,
                        "part_category": part_cat,
                        "node": start_node,
                        "node_name": start_node_name,
                        "bone": bone_name,
                        "end_node": end_node,
                        "end_bone": end_bone_name,
                        "shape_type": shape_type,
                        "status": "skipped",
                        "status_label_ja": "スキップ",
                        "collider_index": None,
                        "existing_collider_indices": [],
                        "collider": None,
                        "reason": "missing_buffer_data",
                        "basis": {
                            "estimation_method": "missing_buffer_data",
                            "vertex_count_total_weighted": 0,
                            "vertex_count_used": 0,
                            "buffer_data_available": False,
                            "detail": (
                                "Input glTF has no vertex buffer data and the supplied "
                                f"geometry summary does not contain 'bones.{bone_name}'."
                            ),
                        },
                    }
                )
                continue

            if shape_type == "capsule":
                collider_obj, basis, reason = _estimate_capsule_collider_from_summary(
                    bone_name=bone_name,
                    start_node=start_node,
                    end_node=end_node,
                    bone_summary=bone_summary,
                    world_matrices=world_matrices,
                    world_inv_cache=world_inv_cache,
                    col_cfg=col_cfg,
                    part_cfg=part_cfg,
                )
            else:
                collider_obj, basis, reason = _estimate_sphere_collider_from_summary(
                    bone_name=bone_name,
                    start_node=start_node,
                    ref_end_node=end_node,
                    bone_summary=bone_summary,
                    world_matrices=world_matrices,
                    world_inv_cache=world_inv_cache,
                    col_cfg=col_cfg,
                    part_cfg=part_cfg,
                )

            if collider_obj is None:
                count_skipped += 1
                summary_skipped_count += 1
                _record_summary_usage(bone_name, slot_name, "unused", reason)
                items.append(
                    {
                        "slot": slot_name,
                        "region": region,
                        "part_category": part_cat,
                        "node": start_node,
                        "node_name": start_node_name,
                        "bone": bone_name,
                        "end_node": end_node,
                        "end_bone": end_bone_name,
                        "shape_type": shape_type,
                        "status": "skipped",
                        "status_label_ja": "スキップ",
                        "collider_index": None,
                        "existing_collider_indices": [],
                        "collider": None,
                        "reason": reason,
                        "basis": basis,
                    }
                )
                continue
            used_geometry_summary = True
        elif is_bufferless_input:
            count_skipped += 1
            bufferless_skipped_count += 1
            items.append(
                {
                    "slot": slot_name,
                    "region": region,
                    "part_category": part_cat,
                    "node": start_node,
                    "node_name": start_node_name,
                    "bone": bone_name,
                    "end_node": end_node,
                    "end_bone": end_bone_name,
                    "shape_type": shape_type,
                    "status": "skipped",
                    "status_label_ja": "スキップ",
                    "collider_index": None,
                    "existing_collider_indices": [],
                    "collider": None,
                    "reason": "missing_buffer_data",
                    "basis": {
                        "estimation_method": "missing_buffer_data",
                        "vertex_count_total_weighted": 0,
                        "vertex_count_used": 0,
                        "buffer_data_available": False,
                        "detail": (
                            "Input glTF has metadata-only accessors without buffer data; "
                            "mesh geometry is unavailable for body collider estimation."
                        ),
                    },
                }
            )
            continue
        else:
            if geometry_summary is not None:
                _record_summary_usage(
                    bone_name, slot_name, "unused", "real_buffer_available"
                )
            if shape_type == "capsule":
                collider_obj, basis, reason = _estimate_capsule_collider(
                    start_node=start_node,
                    end_node=end_node,
                    vertices_local=verts,
                    world_matrices=world_matrices,
                    world_inv_cache=world_inv_cache,
                    col_cfg=col_cfg,
                    part_cfg=part_cfg,
                )
                if collider_obj is None:
                    count_skipped += 1
                    items.append(
                        {
                            "slot": slot_name,
                            "region": region,
                            "part_category": part_cat,
                            "node": start_node,
                            "node_name": start_node_name,
                            "bone": bone_name,
                            "end_node": end_node,
                            "end_bone": end_bone_name,
                            "shape_type": shape_type,
                            "status": "skipped",
                            "status_label_ja": "スキップ",
                            "collider_index": None,
                            "existing_collider_indices": [],
                            "collider": None,
                            "reason": reason,
                            "basis": basis,
                        }
                    )
                    continue
            else:
                collider_obj, basis, reason = _estimate_sphere_collider(
                    start_node=start_node,
                    ref_end_node=end_node,
                    vertices_local=verts,
                    world_matrices=world_matrices,
                    world_inv_cache=world_inv_cache,
                    col_cfg=col_cfg,
                    part_cfg=part_cfg,
                )

        new_idx = base_collider_count + len(new_colliders)
        if used_geometry_summary:
            _record_summary_usage(
                bone_name,
                slot_name,
                "used",
                reason,
                collider_index=new_idx,
                fields_used=basis["geometry_summary_fields_used"],
                values_used=basis["geometry_summary_values"],
            )
        new_colliders.append(collider_obj)
        region_new_indices.setdefault(region, []).append(new_idx)
        count_generated += 1
        generated_by_shape[shape_type] = generated_by_shape.get(shape_type, 0) + 1

        items.append(
            {
                "slot": slot_name,
                "region": region,
                "part_category": part_cat,
                "node": start_node,
                "node_name": start_node_name,
                "bone": bone_name,
                "end_node": end_node,
                "end_bone": end_bone_name,
                "shape_type": shape_type,
                "status": "generated",
                "status_label_ja": "自動生成",
                "collider_index": new_idx,
                "existing_collider_indices": [],
                "collider": copy.deepcopy(collider_obj),
                "reason": reason,
                "basis": basis,
            }
        )

    # Record any pre-existing colliders on non-target bones (e.g., head/hand/custom)
    preserved_other: list[dict[str, Any]] = []
    for c_idx, c_obj in enumerate(existing_colliders_list):
        if not isinstance(c_obj, Mapping):
            continue
        c_node = c_obj.get("node")
        if _is_int(c_node) and int(c_node) not in slot_nodes_seen:
            n_i = int(c_node)
            preserved_other.append(
                {
                    "collider_index": c_idx,
                    "node": n_i,
                    "node_name": (
                        str(nodes[n_i].get("name", f"node_{n_i}"))
                        if 0 <= n_i < len(nodes)
                        else f"node_{n_i}"
                    ),
                    "status": "existing",
                    "status_label_ja": "既存あり",
                    "collider": copy.deepcopy(dict(c_obj)),
                }
            )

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
            for region_key in ("torso", "left_arm", "right_arm", "left_leg", "right_leg"):
                indices = region_new_indices.get(region_key)
                if not indices:
                    continue
                g_idx = len(cg_list)
                g_name = _REGION_GROUP_NAMES[region_key]
                cg_entry = {"name": g_name, "colliders": list(indices)}
                cg_list.append(cg_entry)
                generated_groups.append(
                    {
                        "group_index": g_idx,
                        "name": g_name,
                        "region": region_key,
                        "colliders": list(indices),
                    }
                )
        _ensure_extension_used(result, SPRING_BONE_EXTENSION_NAME)

    if (
        count_generated == 0
        and count_existing == 0
        and bufferless_skipped_count == 0
        and summary_skipped_count == 0
    ):
        warnings.append(
            "No arm, leg, or torso humanoid bones were resolved; no SpringBone colliders generated."
        )

    return {
        "enabled": True,
        "thresholds_used": copy.deepcopy(dict(col_cfg)),
        "items": items,
        "preserved_other_colliders": preserved_other,
        "generated_collider_groups": generated_groups,
        "summary": {
            "total_slots": len(items),
            "generated": count_generated,
            "existing": count_existing,
            "skipped": count_skipped,
            "preserved_other_colliders": len(preserved_other),
            "total_colliders_before": base_collider_count,
            "total_colliders_after": base_collider_count + len(new_colliders),
            "generated_by_shape": generated_by_shape,
        },
    }


# ---------------------------------------------------------------------------
# Public orchestration API, text formatter, file runner, and CLI
# ---------------------------------------------------------------------------


def annotate_gltf(
    gltf: Mapping[str, Any],
    *,
    config: Mapping[str, Any] | None = None,
    config_path: str | Path | None = None,
    generate_first_person: bool = True,
    generate_colliders: bool = True,
    geometry_summary: Mapping[str, Any] | str | Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Generate VRM 1.0 firstPerson meshAnnotations and SpringBone body colliders.

    Optionally accepts ``geometry_summary`` (a validated ``schema_version: 1``
    dict or path to a JSON file) to estimate SpringBone body colliders on
    buffer-less glTF inputs.

    Returns ``(annotated_gltf, basis_report)``. Neither ``gltf``, ``config``,
    nor ``geometry_summary`` is ever mutated.
    """
    if config is not None and config_path is not None:
        raise AnnotateConfigError(
            "Specify at most one of 'config' or 'config_path', not both."
        )
    if not isinstance(generate_first_person, bool):
        raise AnnotateInputError(
            f"generate_first_person must be a bool, got {type(generate_first_person).__name__}."
        )
    if not isinstance(generate_colliders, bool):
        raise AnnotateInputError(
            f"generate_colliders must be a bool, got {type(generate_colliders).__name__}."
        )

    validate_gltf(gltf)

    if config is not None:
        cfg = validate_thresholds(config)
        cfg_source = "<in-memory>"
    else:
        cfg, cfg_source = load_thresholds(config_path)

    geom_summary, geom_summary_source = _resolve_geometry_summary(geometry_summary)

    # Deep-copy input immediately so caller's dict can never be mutated
    result: dict[str, Any] = copy.deepcopy(dict(gltf))
    nodes: list[dict[str, Any]] = result["nodes"]

    parent_map, children_map = _build_node_hierarchy(nodes)
    world_matrices = _compute_world_matrices(nodes, parent_map)
    decoded_buffers = _decode_buffers(result)
    skins_decoded = _decode_skins(result, decoded_buffers, len(nodes))
    bone_to_node, node_to_bone, bone_sources = _resolve_humanoid_bones(result, nodes)

    all_bone_nodes: set[int] = set(bone_to_node.values())
    for skin_joints, _ in skins_decoded:
        all_bone_nodes.update(skin_joints)

    head_node = bone_to_node.get("head")
    if head_node is not None:
        if bool(cfg["first_person"]["include_head_descendants"]):
            head_subtree_nodes = _collect_subtree(head_node, children_map)
        else:
            head_subtree_nodes = [head_node]
    else:
        head_subtree_nodes = []
    head_subtree_set = set(head_subtree_nodes)

    has_glb_embedded_buffers = any(b is None for b in decoded_buffers)
    has_any_buffer_bytes = any(b is not None for b in decoded_buffers)
    accessors_list = result.get("accessors", [])
    bufferless_accessor_indices = [
        idx
        for idx, acc in enumerate(accessors_list)
        if acc.get("bufferView") is None
    ]
    is_bufferless_input = (
        not has_any_buffer_bytes
        and not has_glb_embedded_buffers
        and len(bufferless_accessor_indices) > 0
    )

    warnings: list[str] = []
    if has_glb_embedded_buffers:
        warnings.append(
            "GLB embedded binary buffer detected (no data URI); vertex positions "
            "and skin weights are not read in JSON-dict mode, so collider radii "
            "use bone-length fallback and skinned mesh firstPerson classification "
            "falls back to needs_confirmation."
        )
    elif is_bufferless_input:
        if geom_summary is not None:
            warnings.append(
                f"Buffer-less glTF input detected ({len(bufferless_accessor_indices)} "
                "metadata-only accessor(s) without bufferView/buffer data); "
                "SpringBone body collider slots covered by the supplied geometry "
                "summary are estimated from it, while uncovered geometry-dependent "
                "items are recorded with reason 'missing_buffer_data'."
            )
        else:
            warnings.append(
                f"Buffer-less glTF input detected ({len(bufferless_accessor_indices)} "
                "metadata-only accessor(s) without bufferView/buffer data); "
                "geometry-dependent items (skinned mesh firstPerson weight analysis "
                "and vertex-based SpringBone body collider estimation) are recorded "
                "with reason 'missing_buffer_data', while geometry-independent items "
                "are processed normally."
            )
    elif bufferless_accessor_indices:
        preview = ", ".join(str(i) for i in bufferless_accessor_indices[:8])
        if len(bufferless_accessor_indices) > 8:
            preview += ", ..."
        warnings.append(
            f"Detected {len(bufferless_accessor_indices)} accessor(s) without "
            f"bufferView ([{preview}]); items depending on those accessors cannot "
            "read binary geometry data and are recorded with reason "
            "'missing_buffer_data'."
        )

    if generate_first_person:
        fp_report = _generate_first_person_annotations(
            result,
            fp_cfg=cfg["first_person"],
            nodes=nodes,
            parent_map=parent_map,
            skins_decoded=skins_decoded,
            decoded_buffers=decoded_buffers,
            head_node=head_node,
            head_subtree_set=head_subtree_set,
            all_bone_nodes=all_bone_nodes,
            node_to_bone=node_to_bone,
            warnings=warnings,
        )
    else:
        fp_report = {
            "enabled": False,
            "thresholds_used": copy.deepcopy(cfg["first_person"]),
            "items": [],
            "unreferenced_meshes": [],
            "summary": {
                "total_mesh_nodes": 0,
                "generated": 0,
                "existing": 0,
                "needs_confirmation": 0,
                "generated_by_type": {
                    "thirdPersonOnly": 0,
                    "both": 0,
                    "firstPersonOnly": 0,
                },
            },
        }

    summary_usage_by_bone: dict[str, dict[str, Any]] = {}
    if generate_colliders:
        if has_any_buffer_bytes and geom_summary is not None and geom_summary["bones"]:
            warnings.append(
                "Geometry summary was supplied for an input with real vertex buffers; "
                "vertex-based collider estimation took precedence and summary entries "
                "were not applied."
            )
        col_report = _generate_spring_bone_colliders(
            result,
            col_cfg=cfg["colliders"],
            nodes=nodes,
            parent_map=parent_map,
            world_matrices=world_matrices,
            skins_decoded=skins_decoded,
            decoded_buffers=decoded_buffers,
            bone_to_node=bone_to_node,
            all_bone_nodes=all_bone_nodes,
            warnings=warnings,
            is_bufferless_input=is_bufferless_input,
            geometry_summary=geom_summary,
            has_real_vertex_buffers=has_any_buffer_bytes,
            summary_usage_out=summary_usage_by_bone if geom_summary is not None else None,
        )
    else:
        if geom_summary is not None:
            for b_name in geom_summary["bones"]:
                summary_usage_by_bone[b_name] = {
                    "bone": b_name,
                    "slot": _BONE_TO_COLLIDER_SLOT.get(b_name),
                    "status": "unused",
                    "status_label_ja": "未使用",
                    "reason": "colliders_disabled",
                    "collider_index": None,
                    "fields_used": [],
                    "values_used": {},
                }
        col_report = {
            "enabled": False,
            "thresholds_used": copy.deepcopy(cfg["colliders"]),
            "items": [],
            "preserved_other_colliders": [],
            "generated_collider_groups": [],
            "summary": {
                "total_slots": 0,
                "generated": 0,
                "existing": 0,
                "skipped": 0,
                "preserved_other_colliders": 0,
                "total_colliders_before": 0,
                "total_colliders_after": 0,
                "generated_by_shape": {"capsule": 0, "sphere": 0},
            },
        }

    fp_s = fp_report["summary"]
    col_s = col_report["summary"]

    report: dict[str, Any] = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "config_source": cfg_source,
        "config_used": copy.deepcopy(cfg),
        "bone_resolution": {
            "sources": bone_sources,
            "head_node": head_node,
            "head_subtree_nodes": head_subtree_nodes,
            "resolved_bones": dict(sorted(bone_to_node.items())),
        },
        "first_person": fp_report,
        "colliders": col_report,
        "warnings": warnings,
        "summary": {
            "first_person_generated": fp_s["generated"],
            "first_person_existing": fp_s["existing"],
            "first_person_needs_confirmation": fp_s["needs_confirmation"],
            "colliders_generated": col_s["generated"],
            "colliders_existing": col_s["existing"],
            "colliders_skipped": col_s["skipped"],
        },
    }
    if geom_summary is not None and geom_summary_source is not None:
        report["geometry_summary"] = _build_geometry_summary_report(
            geom_summary,
            geom_summary_source,
            summary_usage_by_bone,
        )
    return result, report


def format_annotate_report_text(report: Mapping[str, Any]) -> str:
    """Format an auto-annotation basis report into human-readable text."""
    lines: list[str] = []
    lines.append("VRM Auto-Annotation Report")
    lines.append("==========================")
    lines.append(f"Config source: {report.get('config_source', 'unknown')}")

    cfg_used = report.get("config_used", {})
    fp_cfg = cfg_used.get("first_person", {})
    col_cfg = cfg_used.get("colliders", {})
    lines.append(
        "firstPerson thresholds: "
        f"thirdPersonOnly >= {fp_cfg.get('head_dominance_third_person_min')} "
        f"(+{fp_cfg.get('threshold_margin')} => {fp_cfg.get('effective_third_person_min')}), "
        f"both <= {fp_cfg.get('head_dominance_both_max')} "
        f"(-{fp_cfg.get('threshold_margin')} => {fp_cfg.get('effective_both_max')})"
    )
    parts_cfg = col_cfg.get("parts", {})
    part_summaries = []
    for pname in REQUIRED_PART_CATEGORIES:
        pc = parts_cfg.get(pname, {})
        part_summaries.append(
            f"{pname}(p{int(round(float(pc.get('radius_percentile', 0)) * 100))}, "
            f"+{float(pc.get('radius_margin_ratio', 0)) * 100:.1f}%, "
            f"+{float(pc.get('radius_padding_m', 0)) * 1000:.1f}mm)"
        )
    lines.append("Collider margins: " + ", ".join(part_summaries))

    summary = report.get("summary", {})
    lines.append("")
    lines.append(
        "Summary: "
        f"firstPerson(generated={summary.get('first_person_generated', 0)}, "
        f"existing={summary.get('first_person_existing', 0)}, "
        f"needs_confirmation={summary.get('first_person_needs_confirmation', 0)}), "
        f"colliders(generated={summary.get('colliders_generated', 0)}, "
        f"existing={summary.get('colliders_existing', 0)}, "
        f"skipped={summary.get('colliders_skipped', 0)})"
    )

    fp_section = report.get("first_person", {})
    if fp_section.get("enabled"):
        lines.append("")
        lines.append("[firstPerson meshAnnotations]")
        for item in fp_section.get("items", []):
            basis = item.get("basis", {})
            ratio = basis.get("head_weight_ratio")
            ratio_str = "N/A" if ratio is None else f"{ratio:.4f}"
            lines.append(
                f"  - node={item['node']} ({item['node_name']}) mesh={item['mesh']} ({item['mesh_name']}): "
                f"{item['status']} ({item['status_label_ja']}) type={item.get('assigned_type')} "
                f"head_ratio={ratio_str} reason={item.get('reason')}"
            )

    col_section = report.get("colliders", {})
    if col_section.get("enabled"):
        lines.append("")
        lines.append("[SpringBone colliders]")
        for item in col_section.get("items", []):
            basis = item.get("basis", {})
            if item["status"] == "generated":
                extra = ""
                if basis.get("estimation_method") == "geometry_summary":
                    extra = (
                        f", summary={basis.get('geometry_summary_key')}"
                        f", fields={basis.get('geometry_summary_fields_used')}"
                    )
                lines.append(
                    f"  - {item['slot']} [{item['shape_type']}] node={item['node']} ({item['bone']}): "
                    f"generated (自動生成) raw_r={basis.get('raw_radius_m')}m -> "
                    f"final_r={basis.get('final_radius_m')}m "
                    f"(verts={basis.get('vertex_count_used')}, method={basis.get('estimation_method')}{extra})"
                )
            elif item["status"] == "existing":
                lines.append(
                    f"  - {item['slot']} [{item['shape_type']}] node={item['node']} ({item['bone']}): "
                    f"existing (既存あり) indices={item.get('existing_collider_indices')}"
                )
            else:
                lines.append(
                    f"  - {item['slot']} [{item['shape_type']}] bone={item['bone']}: "
                    f"skipped (スキップ) reason={item.get('reason')}"
                )

    if "geometry_summary" in report:
        gs = report["geometry_summary"]
        gs_s = gs.get("summary", {})
        lines.append("")
        lines.append("[Geometry Summary]")
        lines.append(
            f"  source={gs.get('source', '<unknown>')} "
            f"(schema_version={gs.get('schema_version')}, "
            f"used={gs_s.get('bones_used', 0)}, unused={gs_s.get('bones_unused', 0)})"
        )
        for gs_item in gs.get("items", []):
            if gs_item.get("status") == "used":
                lines.append(
                    f"  - bones.{gs_item['bone']} ({gs_item.get('slot')}): "
                    f"used ({gs_item.get('status_label_ja')}) "
                    f"fields={gs_item.get('fields_used')} "
                    f"values={gs_item.get('values_used')}"
                )
            else:
                lines.append(
                    f"  - bones.{gs_item['bone']} ({gs_item.get('slot')}): "
                    f"unused ({gs_item.get('status_label_ja')}) "
                    f"reason={gs_item.get('reason')}"
                )

    warnings = report.get("warnings", [])
    if warnings:
        lines.append("")
        lines.append("[Warnings]")
        for w in warnings:
            lines.append(f"  ! {w}")

    return "\n".join(lines) + "\n"


def _same_path(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return str(a) == str(b)


def annotate_file(
    input_path: str | Path,
    output_path: str | Path,
    report_path: str | Path | None = None,
    *,
    text_report_path: str | Path | None = None,
    config_path: str | Path | None = None,
    generate_first_person: bool = True,
    generate_colliders: bool = True,
    geometry_summary: Mapping[str, Any] | str | Path | None = None,
    indent: int = 2,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Read a glTF JSON file, run auto-annotation, and write new output files.

    Never overwrites ``input_path``, ``config_path``, or ``geometry_summary``
    and writes no output files if validation or annotation fails.
    """
    in_p = Path(input_path)
    out_p = Path(output_path)
    rep_p = Path(report_path) if report_path is not None else None
    txt_p = Path(text_report_path) if text_report_path is not None else None
    cfg_p = Path(config_path) if config_path is not None else DEFAULT_CONFIG_PATH
    gs_p = Path(geometry_summary) if isinstance(geometry_summary, (str, Path)) else None

    if not in_p.is_file():
        raise AnnotateInputError(f"Input file not found: {in_p}")
    if _same_path(out_p, in_p):
        raise AnnotateInputError(
            f"Refusing to overwrite input file '{in_p}'; specify a distinct output path."
        )
    if _same_path(out_p, cfg_p):
        raise AnnotateInputError(
            f"Refusing to overwrite config file '{cfg_p}'; specify a distinct output path."
        )
    if gs_p is not None and _same_path(out_p, gs_p):
        raise AnnotateInputError(
            f"Refusing to overwrite geometry summary file '{gs_p}'; specify a distinct output path."
        )
    if rep_p is not None:
        if (
            _same_path(rep_p, in_p)
            or _same_path(rep_p, cfg_p)
            or _same_path(rep_p, out_p)
            or (gs_p is not None and _same_path(rep_p, gs_p))
        ):
            raise AnnotateInputError(
                f"Report path '{rep_p}' must be distinct from input, output, config, and geometry summary paths."
            )
    if txt_p is not None:
        if (
            _same_path(txt_p, in_p)
            or _same_path(txt_p, cfg_p)
            or _same_path(txt_p, out_p)
            or (rep_p is not None and _same_path(txt_p, rep_p))
            or (gs_p is not None and _same_path(txt_p, gs_p))
        ):
            raise AnnotateInputError(
                f"Text report path '{txt_p}' must be distinct from input, output, report, config, and geometry summary paths."
            )

    if glb_io.is_glb_path(in_p):
        try:
            glb_doc = glb_io.read_glb_file(in_p)
        except glb_io.GlbError as exc:
            raise AnnotateInputError(str(exc)) from exc

        annotated, raw_report = annotate_gltf(
            glb_doc.gltf,
            config_path=config_path,
            generate_first_person=generate_first_person,
            generate_colliders=generate_colliders,
            geometry_summary=geometry_summary,
        )
        report = dict(raw_report)
        if glb_doc.unknown_chunks:
            report["glb_unknown_chunks"] = [
                dict(chunk) for chunk in glb_doc.unknown_chunks
            ]

        try:
            out_glb_bytes = glb_io.build_glb(annotated, glb_doc.bin_chunk)
        except glb_io.GlbError as exc:
            raise AnnotateInputError(
                f"Failed to build output GLB '{out_p}': {exc}"
            ) from exc

        rep_text = (
            json.dumps(report, indent=indent, ensure_ascii=False) + "\n"
            if rep_p is not None
            else None
        )
        txt_payload: str | None = None
        if txt_p is not None:
            txt_payload = format_annotate_report_text(report)
            if glb_doc.unknown_chunks:
                txt_payload = (
                    txt_payload
                    + "\n"
                    + glb_io.format_unknown_chunks_note(glb_doc.unknown_chunks)
                )

        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_bytes(out_glb_bytes)
        if rep_p is not None and rep_text is not None:
            rep_p.parent.mkdir(parents=True, exist_ok=True)
            rep_p.write_text(rep_text, encoding="utf-8")
        if txt_p is not None and txt_payload is not None:
            txt_p.parent.mkdir(parents=True, exist_ok=True)
            txt_p.write_text(txt_payload, encoding="utf-8")
        return annotated, report

    try:
        raw_text = in_p.read_text(encoding="utf-8")
    except OSError as exc:
        raise AnnotateInputError(f"Failed to read input file '{in_p}': {exc}") from exc
    try:
        gltf_data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise AnnotateInputError(f"Invalid JSON in input file '{in_p}': {exc}") from exc

    annotated, report = annotate_gltf(
        gltf_data,
        config_path=config_path,
        generate_first_person=generate_first_person,
        generate_colliders=generate_colliders,
        geometry_summary=geometry_summary,
    )

    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_text(
        json.dumps(annotated, indent=indent, ensure_ascii=False) + "\n",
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
        txt_p.write_text(format_annotate_report_text(report), encoding="utf-8")

    return annotated, report


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="convert_annotate.py",
        description=(
            "Auto-generate VRM 1.0 firstPerson meshAnnotations and SpringBone "
            "body colliders (arm/leg/torso) from a glTF 2.0 JSON file."
        ),
    )
    parser.add_argument(
        "input",
        help="Input glTF 2.0 JSON (.gltf/.json) or GLB/VRM (.vrm/.glb) file path.",
    )
    parser.add_argument(
        "-o",
        "--output",
        default=None,
        help=(
            "Output annotated path (GLB/VRM for .vrm/.glb input, glTF JSON for "
            ".gltf/.json input; default: <stem>.annotated.<ext>)."
        ),
    )
    parser.add_argument(
        "-r",
        "--report",
        default=None,
        help="Output basis report JSON path (default: <stem>.annotate_report.json).",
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
        "--geometry-summary",
        default=None,
        help=(
            "Optional per-bone geometry summary JSON path (schema_version 1) "
            "for SpringBone body collider estimation on buffer-less glTF inputs."
        ),
    )
    parser.add_argument(
        "--no-first-person",
        action="store_true",
        help="Disable firstPerson meshAnnotation generation.",
    )
    parser.add_argument(
        "--no-colliders",
        action="store_true",
        help="Disable SpringBone body collider generation.",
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
        else (
            in_path.with_name(f"{in_path.stem}.annotated{in_path.suffix}")
            if glb_io.is_glb_path(in_path)
            else in_path.with_name(f"{in_path.stem}.annotated.json")
        )
    )
    rep_path = (
        Path(args.report)
        if args.report is not None
        else in_path.with_name(f"{in_path.stem}.annotate_report.json")
    )

    try:
        _, report = annotate_file(
            input_path=in_path,
            output_path=out_path,
            report_path=rep_path,
            text_report_path=args.text_report,
            config_path=args.config,
            generate_first_person=not args.no_first_person,
            generate_colliders=not args.no_colliders,
            geometry_summary=args.geometry_summary,
            indent=args.indent,
        )
    except (AnnotateError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    s = report["summary"]
    print(
        "Auto-annotation complete: "
        f"firstPerson(generated={s['first_person_generated']}, "
        f"existing={s['first_person_existing']}, "
        f"needs_confirmation={s['first_person_needs_confirmation']}), "
        f"colliders(generated={s['colliders_generated']}, "
        f"existing={s['colliders_existing']}, "
        f"skipped={s['colliders_skipped']}). "
        f"Output: {out_path} | Report: {rep_path}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
