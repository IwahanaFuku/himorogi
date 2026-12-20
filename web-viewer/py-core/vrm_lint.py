"""VRM / glTF quality diagnostics (lint) module and CLI.

Performs read-only health checks on a glTF 2.0 / VRM (1.0 or 0.x) JSON
dictionary and reports per-item status, 3-level severity (error / warning /
info), and concrete measured evidence values in both JSON and human-readable
text formats. All severity thresholds are loaded from an external JSON
configuration file (default: ``rules/lint_thresholds.json``) rather than
hard-coded in source code.

Diagnostic categories (initial set):
- structure: polygon count, mesh count, material count, bone count,
  max bone influences per vertex
- expressions: required/recommended preset assignments (blink, lip-sync,
  emotions), unused morph targets, unassigned morph targets
- spring_bone: SpringBone presence, collider presence/count, joint count
- textures: non-power-of-two dimensions, oversized dimensions, format skew
- meta: required metadata fields (name/authors), licenseUrl presence,
  restrictive usage/content settings
- other: twist bone presence, firstPerson annotations, unused nodes,
  unused materials

This module is strictly diagnostic (no auto-fix), never mutates the input
dict, uses the Python standard library only, and performs no network access.
"""

from __future__ import annotations

import argparse
import base64
import copy
import json
import math
import struct
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

REPORT_SCHEMA_VERSION = 1
CONFIG_SCHEMA_VERSIONS = frozenset({1})
DEFAULT_CONFIG_PATH = (
    Path(__file__).resolve().parent / "rules" / "lint_thresholds.json"
)

VALID_SEVERITIES = frozenset({"error", "warning", "info"})
VALID_STATUSES = frozenset({"ok", "issue"})
SEVERITY_RANK: dict[str, int] = {"info": 1, "warning": 2, "error": 3}

CATEGORY_ORDER: tuple[str, ...] = (
    "structure",
    "expressions",
    "spring_bone",
    "textures",
    "meta",
    "other",
)

# glTF 2.0 primitive modes
_MODE_POINTS = 0
_MODE_LINES = 1
_MODE_LINE_LOOP = 2
_MODE_LINE_STRIP = 3
_MODE_TRIANGLES = 4
_MODE_TRIANGLE_STRIP = 5
_MODE_TRIANGLE_FAN = 6
_VALID_PRIMITIVE_MODES = frozenset(range(7))

# glTF 2.0 component types relevant to WEIGHTS decoding
_COMP_UNSIGNED_BYTE = 5121
_COMP_UNSIGNED_SHORT = 5123
_COMP_FLOAT = 5126

# VRM 0.x -> canonical VRM 1.0 expression preset mapping
_VRM0_PRESET_TO_VRM1: dict[str, str] = {
    "a": "aa",
    "i": "ih",
    "u": "ou",
    "e": "ee",
    "o": "oh",
    "blink": "blink",
    "blink_l": "blinkLeft",
    "blink_r": "blinkRight",
    "joy": "happy",
    "angry": "angry",
    "sorrow": "sad",
    "fun": "relaxed",
    "surprised": "surprised",
    "lookup": "lookUp",
    "lookdown": "lookDown",
    "lookleft": "lookLeft",
    "lookright": "lookRight",
    "neutral": "neutral",
}

_EXT_TO_MIME: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".ktx2": "image/ktx2",
    ".ktx": "image/ktx",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".tga": "image/tga",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".dds": "image/vnd-ms.dds",
}


class LintError(ValueError):
    """Base exception for VRM lint validation and configuration errors."""


class LintValidationError(LintError):
    """Raised when glTF JSON input or CLI path arguments fail validation."""


class LintConfigError(LintError):
    """Raised when an external threshold configuration cannot be loaded or validated."""


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _as_dict(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _fmt_bound(value: int | float | None, unit: str = "") -> str:
    return "disabled" if value is None else f"{value}{unit}"


def _check_severity_name(value: Any, path: str) -> str:
    if not isinstance(value, str) or value not in VALID_SEVERITIES:
        raise LintConfigError(
            f"Invalid threshold config at '{path}': must be one of "
            f"{sorted(VALID_SEVERITIES)}, got {value!r}."
        )
    return value


def _check_optional_nonneg_int(value: Any, path: str) -> int | None:
    if value is None:
        return None
    if not _is_int(value) or value < 0:
        raise LintConfigError(
            f"Invalid threshold config at '{path}': must be a non-negative integer "
            f"or null, got {value!r}."
        )
    return int(value)


def _check_nonneg_int(value: Any, path: str) -> int:
    if not _is_int(value) or value < 0:
        raise LintConfigError(
            f"Invalid threshold config at '{path}': must be a non-negative integer, "
            f"got {value!r}."
        )
    return int(value)


def _check_optional_ratio(value: Any, path: str) -> float | None:
    if value is None:
        return None
    if not _is_number(value) or not (0.0 <= float(value) <= 1.0):
        raise LintConfigError(
            f"Invalid threshold config at '{path}': must be a finite number in "
            f"[0.0, 1.0] or null, got {value!r}."
        )
    return float(value)


def _check_nonneg_float(value: Any, path: str) -> float:
    if not _is_number(value) or float(value) < 0.0:
        raise LintConfigError(
            f"Invalid threshold config at '{path}': must be a non-negative finite "
            f"number, got {value!r}."
        )
    return float(value)


def _check_str_list(value: Any, path: str) -> list[str]:
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item != "" for item in value
    ):
        raise LintConfigError(
            f"Invalid threshold config at '{path}': must be a list of non-empty strings."
        )
    return list(value)


def _check_ordered_bounds(
    lower: int | float | None,
    upper: int | float | None,
    lower_path: str,
    upper_path: str,
) -> None:
    if lower is not None and upper is not None and lower > upper:
        raise LintConfigError(
            f"Invalid threshold config: '{lower_path}' ({lower}) cannot exceed "
            f"'{upper_path}' ({upper})."
        )


def _require_section(parent: Mapping[str, Any], key: str, path: str) -> Mapping[str, Any]:
    if key not in parent or not isinstance(parent[key], Mapping):
        raise LintConfigError(
            f"Invalid threshold config: missing or non-object section '{path}'."
        )
    return parent[key]


def validate_thresholds(config: Mapping[str, Any]) -> dict[str, Any]:
    """Validate an external threshold configuration dict and return a detached copy."""
    if not isinstance(config, Mapping):
        raise LintConfigError(
            f"Threshold config must be a JSON object (dict), got {type(config).__name__}."
        )

    schema_version = config.get("schema_version")
    if not _is_int(schema_version) or schema_version not in CONFIG_SCHEMA_VERSIONS:
        raise LintConfigError(
            f"Unsupported threshold config schema_version: {schema_version!r} "
            f"(supported: {sorted(CONFIG_SCHEMA_VERSIONS)})."
        )

    # structure
    sec_struct = _require_section(config, "structure", "structure")
    for key in ("polygon_count", "mesh_count", "material_count", "bone_count"):
        sub = _require_section(sec_struct, key, f"structure.{key}")
        w = _check_optional_nonneg_int(sub.get("warning_max"), f"structure.{key}.warning_max")
        e = _check_optional_nonneg_int(sub.get("error_max"), f"structure.{key}.error_max")
        _check_ordered_bounds(
            w, e, f"structure.{key}.warning_max", f"structure.{key}.error_max"
        )
    sub_inf = _require_section(sec_struct, "max_bone_influences", "structure.max_bone_influences")
    w_inf = _check_optional_nonneg_int(
        sub_inf.get("warning_max"), "structure.max_bone_influences.warning_max"
    )
    e_inf = _check_optional_nonneg_int(
        sub_inf.get("error_max"), "structure.max_bone_influences.error_max"
    )
    _check_ordered_bounds(
        w_inf,
        e_inf,
        "structure.max_bone_influences.warning_max",
        "structure.max_bone_influences.error_max",
    )
    _check_nonneg_float(
        sub_inf.get("weight_epsilon"), "structure.max_bone_influences.weight_epsilon"
    )

    # expressions
    sec_expr = _require_section(config, "expressions", "expressions")
    sub_req = _require_section(sec_expr, "required_presets", "expressions.required_presets")
    _check_str_list(
        sub_req.get("error_if_missing"), "expressions.required_presets.error_if_missing"
    )
    _check_str_list(
        sub_req.get("warning_if_missing"), "expressions.required_presets.warning_if_missing"
    )
    _check_str_list(
        sub_req.get("info_if_missing"), "expressions.required_presets.info_if_missing"
    )

    sub_unused_m = _require_section(sec_expr, "unused_morphs", "expressions.unused_morphs")
    w_um = _check_optional_nonneg_int(
        sub_unused_m.get("warning_max"), "expressions.unused_morphs.warning_max"
    )
    e_um = _check_optional_nonneg_int(
        sub_unused_m.get("error_max"), "expressions.unused_morphs.error_max"
    )
    _check_ordered_bounds(
        w_um, e_um, "expressions.unused_morphs.warning_max", "expressions.unused_morphs.error_max"
    )
    _check_nonneg_float(
        sub_unused_m.get("zero_weight_epsilon"),
        "expressions.unused_morphs.zero_weight_epsilon",
    )

    sub_unass_m = _require_section(sec_expr, "unassigned_morphs", "expressions.unassigned_morphs")
    i_un = _check_optional_nonneg_int(
        sub_unass_m.get("info_max"), "expressions.unassigned_morphs.info_max"
    )
    w_un = _check_optional_nonneg_int(
        sub_unass_m.get("warning_max"), "expressions.unassigned_morphs.warning_max"
    )
    e_un = _check_optional_nonneg_int(
        sub_unass_m.get("error_max"), "expressions.unassigned_morphs.error_max"
    )
    _check_ordered_bounds(
        i_un, w_un, "expressions.unassigned_morphs.info_max", "expressions.unassigned_morphs.warning_max"
    )
    _check_ordered_bounds(
        w_un, e_un, "expressions.unassigned_morphs.warning_max", "expressions.unassigned_morphs.error_max"
    )

    # spring_bone
    sec_sb = _require_section(config, "spring_bone", "spring_bone")
    sub_sb_p = _require_section(sec_sb, "presence", "spring_bone.presence")
    _check_severity_name(
        sub_sb_p.get("missing_severity"), "spring_bone.presence.missing_severity"
    )
    sub_sb_c = _require_section(sec_sb, "colliders", "spring_bone.colliders")
    _check_severity_name(
        sub_sb_c.get("missing_when_springs_present_severity"),
        "spring_bone.colliders.missing_when_springs_present_severity",
    )
    w_col = _check_optional_nonneg_int(
        sub_sb_c.get("warning_max"), "spring_bone.colliders.warning_max"
    )
    e_col = _check_optional_nonneg_int(
        sub_sb_c.get("error_max"), "spring_bone.colliders.error_max"
    )
    _check_ordered_bounds(
        w_col, e_col, "spring_bone.colliders.warning_max", "spring_bone.colliders.error_max"
    )
    sub_sb_j = _require_section(sec_sb, "joint_count", "spring_bone.joint_count")
    w_jt = _check_optional_nonneg_int(
        sub_sb_j.get("warning_max"), "spring_bone.joint_count.warning_max"
    )
    e_jt = _check_optional_nonneg_int(
        sub_sb_j.get("error_max"), "spring_bone.joint_count.error_max"
    )
    _check_ordered_bounds(
        w_jt, e_jt, "spring_bone.joint_count.warning_max", "spring_bone.joint_count.error_max"
    )

    # textures
    sec_tex = _require_section(config, "textures", "textures")
    sub_npot = _require_section(sec_tex, "non_power_of_two", "textures.non_power_of_two")
    w_npot = _check_optional_nonneg_int(
        sub_npot.get("warning_max"), "textures.non_power_of_two.warning_max"
    )
    e_npot = _check_optional_nonneg_int(
        sub_npot.get("error_max"), "textures.non_power_of_two.error_max"
    )
    _check_ordered_bounds(
        w_npot, e_npot, "textures.non_power_of_two.warning_max", "textures.non_power_of_two.error_max"
    )
    sub_over = _require_section(sec_tex, "oversized", "textures.oversized")
    w_ov = _check_optional_nonneg_int(
        sub_over.get("warning_max_dimension"), "textures.oversized.warning_max_dimension"
    )
    e_ov = _check_optional_nonneg_int(
        sub_over.get("error_max_dimension"), "textures.oversized.error_max_dimension"
    )
    _check_ordered_bounds(
        w_ov,
        e_ov,
        "textures.oversized.warning_max_dimension",
        "textures.oversized.error_max_dimension",
    )
    sub_fmt = _require_section(sec_tex, "format_skew", "textures.format_skew")
    _check_str_list(sub_fmt.get("allowed_formats"), "textures.format_skew.allowed_formats")
    _check_severity_name(
        sub_fmt.get("non_standard_severity"), "textures.format_skew.non_standard_severity"
    )
    _check_severity_name(
        sub_fmt.get("unknown_format_severity"), "textures.format_skew.unknown_format_severity"
    )
    _check_nonneg_int(
        sub_fmt.get("min_images_for_skew"), "textures.format_skew.min_images_for_skew"
    )
    w_r = _check_optional_ratio(
        sub_fmt.get("warning_dominant_ratio"), "textures.format_skew.warning_dominant_ratio"
    )
    e_r = _check_optional_ratio(
        sub_fmt.get("error_dominant_ratio"), "textures.format_skew.error_dominant_ratio"
    )
    _check_ordered_bounds(
        w_r, e_r, "textures.format_skew.warning_dominant_ratio", "textures.format_skew.error_dominant_ratio"
    )
    _check_severity_name(
        sub_fmt.get("skew_severity"), "textures.format_skew.skew_severity"
    )

    # meta
    sec_meta = _require_section(config, "meta", "meta")
    sub_mr = _require_section(sec_meta, "required_fields", "meta.required_fields")
    _check_str_list(sub_mr.get("required"), "meta.required_fields.required")
    _check_str_list(sub_mr.get("recommended"), "meta.required_fields.recommended")
    _check_severity_name(
        sub_mr.get("missing_required_severity"),
        "meta.required_fields.missing_required_severity",
    )
    _check_severity_name(
        sub_mr.get("missing_recommended_severity"),
        "meta.required_fields.missing_recommended_severity",
    )

    sub_ml = _require_section(sec_meta, "license_url", "meta.license_url")
    _check_severity_name(
        sub_ml.get("missing_severity"), "meta.license_url.missing_severity"
    )
    _check_severity_name(
        sub_ml.get("invalid_scheme_severity"), "meta.license_url.invalid_scheme_severity"
    )
    if not isinstance(sub_ml.get("require_http_scheme"), bool):
        raise LintConfigError(
            "Invalid threshold config at 'meta.license_url.require_http_scheme': must be a bool."
        )

    sub_mres = _require_section(sec_meta, "restrictive_settings", "meta.restrictive_settings")
    for rkey in ("usage_restrictions", "content_restrictions"):
        rmap = _require_section(sub_mres, rkey, f"meta.restrictive_settings.{rkey}")
        for field_name, vals in rmap.items():
            if not isinstance(field_name, str) or not isinstance(vals, list):
                raise LintConfigError(
                    f"Invalid threshold config at 'meta.restrictive_settings.{rkey}.{field_name}': "
                    "values must be a list."
                )
    ui = _check_optional_nonneg_int(
        sub_mres.get("usage_info_max"), "meta.restrictive_settings.usage_info_max"
    )
    uw = _check_optional_nonneg_int(
        sub_mres.get("usage_warning_max"), "meta.restrictive_settings.usage_warning_max"
    )
    ue = _check_optional_nonneg_int(
        sub_mres.get("usage_error_max"), "meta.restrictive_settings.usage_error_max"
    )
    _check_ordered_bounds(
        ui, uw, "meta.restrictive_settings.usage_info_max", "meta.restrictive_settings.usage_warning_max"
    )
    _check_ordered_bounds(
        uw, ue, "meta.restrictive_settings.usage_warning_max", "meta.restrictive_settings.usage_error_max"
    )

    # other
    sec_other = _require_section(config, "other", "other")
    sub_tw = _require_section(sec_other, "twist_bones", "other.twist_bones")
    _check_severity_name(
        sub_tw.get("missing_severity"), "other.twist_bones.missing_severity"
    )
    _check_str_list(sub_tw.get("name_patterns"), "other.twist_bones.name_patterns")

    sub_fp = _require_section(sec_other, "first_person", "other.first_person")
    _check_severity_name(
        sub_fp.get("missing_severity"), "other.first_person.missing_severity"
    )

    for key in ("unused_nodes", "unused_materials"):
        sub = _require_section(sec_other, key, f"other.{key}")
        w = _check_optional_nonneg_int(sub.get("warning_max"), f"other.{key}.warning_max")
        e = _check_optional_nonneg_int(sub.get("error_max"), f"other.{key}.error_max")
        _check_ordered_bounds(w, e, f"other.{key}.warning_max", f"other.{key}.error_max")

    return copy.deepcopy(dict(config))


def load_thresholds(config_path: str | Path | None = None) -> dict[str, Any]:
    """Load and validate an external threshold JSON file."""
    path = Path(config_path) if config_path is not None else DEFAULT_CONFIG_PATH
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise LintConfigError(f"Failed to read threshold config '{path}': {exc}") from exc

    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise LintConfigError(
            f"Failed to parse threshold config JSON '{path}': {exc}"
        ) from exc

    return validate_thresholds(parsed)


def _validate_index(value: Any, upper: int, path: str) -> int:
    if not _is_int(value) or value < 0 or value >= upper:
        raise LintValidationError(
            f"Invalid glTF input: {path} index {value!r} out of range [0, {upper})."
        )
    return int(value)


def validate_gltf_input(gltf: Any) -> None:
    """Validate structural integrity of a glTF 2.0 JSON dict without mutating it."""
    if not isinstance(gltf, Mapping):
        raise LintValidationError(
            f"Invalid glTF input: expected a JSON object (dict), got {type(gltf).__name__}."
        )

    asset = gltf.get("asset")
    if not isinstance(asset, Mapping):
        raise LintValidationError(
            "Invalid glTF input: missing or non-object required 'asset' field."
        )
    version = asset.get("version")
    if not isinstance(version, str) or not version.strip():
        raise LintValidationError(
            "Invalid glTF input: missing or invalid 'asset.version' string."
        )
    if not version.strip().startswith("2."):
        raise LintValidationError(
            f"Invalid glTF input: unsupported glTF 'asset.version' {version!r} (expected 2.x)."
        )

    array_keys = (
        "scenes",
        "nodes",
        "meshes",
        "materials",
        "textures",
        "images",
        "samplers",
        "skins",
        "accessors",
        "bufferViews",
        "buffers",
        "animations",
    )
    lengths: dict[str, int] = {}
    for key in array_keys:
        if key in gltf:
            val = gltf[key]
            if not isinstance(val, list):
                raise LintValidationError(
                    f"Invalid glTF input: '{key}' must be a list, got {type(val).__name__}."
                )
            for idx, elem in enumerate(val):
                if not isinstance(elem, Mapping):
                    raise LintValidationError(
                        f"Invalid glTF input: '{key}[{idx}]' must be an object (dict), "
                        f"got {type(elem).__name__}."
                    )
            lengths[key] = len(val)
        else:
            lengths[key] = 0

    if "extensions" in gltf and not isinstance(gltf["extensions"], Mapping):
        raise LintValidationError(
            "Invalid glTF input: 'extensions' must be an object (dict)."
        )
    for ext_list_key in ("extensionsUsed", "extensionsRequired"):
        if ext_list_key in gltf:
            el = gltf[ext_list_key]
            if not isinstance(el, list) or not all(isinstance(x, str) for x in el):
                raise LintValidationError(
                    f"Invalid glTF input: '{ext_list_key}' must be a list of strings."
                )

    for idx, bv in enumerate(gltf.get("bufferViews", [])):
        if "buffer" in bv:
            _validate_index(bv["buffer"], lengths["buffers"], f"bufferViews[{idx}].buffer")

    for idx, acc in enumerate(gltf.get("accessors", [])):
        if "count" in acc:
            if not _is_int(acc["count"]) or acc["count"] < 0:
                raise LintValidationError(
                    f"Invalid glTF input: accessors[{idx}].count must be a non-negative integer."
                )
        if "bufferView" in acc:
            _validate_index(
                acc["bufferView"], lengths["bufferViews"], f"accessors[{idx}].bufferView"
            )

    for s_idx, scene in enumerate(gltf.get("scenes", [])):
        if "nodes" in scene:
            s_nodes = scene["nodes"]
            if not isinstance(s_nodes, list):
                raise LintValidationError(
                    f"Invalid glTF input: scenes[{s_idx}].nodes must be a list."
                )
            for n_pos, n_idx in enumerate(s_nodes):
                _validate_index(
                    n_idx, lengths["nodes"], f"scenes[{s_idx}].nodes[{n_pos}]"
                )

    for n_idx, node in enumerate(gltf.get("nodes", [])):
        if "children" in node:
            children = node["children"]
            if not isinstance(children, list):
                raise LintValidationError(
                    f"Invalid glTF input: nodes[{n_idx}].children must be a list."
                )
            for c_pos, c_idx in enumerate(children):
                _validate_index(
                    c_idx, lengths["nodes"], f"nodes[{n_idx}].children[{c_pos}]"
                )
        if "mesh" in node:
            _validate_index(node["mesh"], lengths["meshes"], f"nodes[{n_idx}].mesh")
        if "skin" in node:
            _validate_index(node["skin"], lengths["skins"], f"nodes[{n_idx}].skin")

    for sk_idx, skin in enumerate(gltf.get("skins", [])):
        if "joints" in skin:
            joints = skin["joints"]
            if not isinstance(joints, list):
                raise LintValidationError(
                    f"Invalid glTF input: skins[{sk_idx}].joints must be a list."
                )
            for j_pos, j_idx in enumerate(joints):
                _validate_index(
                    j_idx, lengths["nodes"], f"skins[{sk_idx}].joints[{j_pos}]"
                )
        if "skeleton" in skin:
            _validate_index(
                skin["skeleton"], lengths["nodes"], f"skins[{sk_idx}].skeleton"
            )

    for m_idx, mesh in enumerate(gltf.get("meshes", [])):
        if "primitives" in mesh:
            prims = mesh["primitives"]
            if not isinstance(prims, list):
                raise LintValidationError(
                    f"Invalid glTF input: meshes[{m_idx}].primitives must be a list."
                )
            for p_idx, prim in enumerate(prims):
                if not isinstance(prim, Mapping):
                    raise LintValidationError(
                        f"Invalid glTF input: meshes[{m_idx}].primitives[{p_idx}] must be an object."
                    )
                if "mode" in prim:
                    mode = prim["mode"]
                    if not _is_int(mode) or mode not in _VALID_PRIMITIVE_MODES:
                        raise LintValidationError(
                            f"Invalid glTF input: meshes[{m_idx}].primitives[{p_idx}].mode "
                            f"must be an integer in 0..6, got {mode!r}."
                        )
                if "indices" in prim:
                    _validate_index(
                        prim["indices"],
                        lengths["accessors"],
                        f"meshes[{m_idx}].primitives[{p_idx}].indices",
                    )
                if "material" in prim:
                    _validate_index(
                        prim["material"],
                        lengths["materials"],
                        f"meshes[{m_idx}].primitives[{p_idx}].material",
                    )
                if "attributes" in prim:
                    attrs = prim["attributes"]
                    if not isinstance(attrs, Mapping):
                        raise LintValidationError(
                            f"Invalid glTF input: meshes[{m_idx}].primitives[{p_idx}].attributes "
                            "must be an object."
                        )
                    for a_name, a_idx in attrs.items():
                        _validate_index(
                            a_idx,
                            lengths["accessors"],
                            f"meshes[{m_idx}].primitives[{p_idx}].attributes.{a_name}",
                        )
                if "targets" in prim and not isinstance(prim["targets"], list):
                    raise LintValidationError(
                        f"Invalid glTF input: meshes[{m_idx}].primitives[{p_idx}].targets "
                        "must be a list."
                    )

    for img_idx, image in enumerate(gltf.get("images", [])):
        if "bufferView" in image:
            _validate_index(
                image["bufferView"], lengths["bufferViews"], f"images[{img_idx}].bufferView"
            )
    for tex_idx, tex in enumerate(gltf.get("textures", [])):
        if "source" in tex:
            _validate_index(
                tex["source"], lengths["images"], f"textures[{tex_idx}].source"
            )

def _detect_vrm_version(gltf: Mapping[str, Any]) -> str:
    exts = gltf.get("extensions")
    if isinstance(exts, Mapping):
        if isinstance(exts.get("VRMC_vrm"), Mapping):
            return "1.0"
        if isinstance(exts.get("VRM"), Mapping):
            return "0.x"
    return "none"


def _evaluate_upper_thresholds(
    value: int | float,
    *,
    info_max: int | float | None = None,
    warning_max: int | float | None = None,
    error_max: int | float | None = None,
) -> tuple[str, str]:
    """Evaluate value against ascending (info_max <= warning_max <= error_max) bounds.

    Returns ``(status, severity)`` where status is ``"ok"`` or ``"issue"`` and
    severity is always one of ``"info"``, ``"warning"``, ``"error"``.
    """
    if error_max is not None and value > error_max:
        return "issue", "error"
    if warning_max is not None and value > warning_max:
        return "issue", "warning"
    if info_max is not None and value > info_max:
        return "issue", "info"
    return "ok", "info"


def _make_check(
    *,
    check_id: str,
    category: str,
    name: str,
    status: str,
    severity: str,
    message: str,
    evidence: dict[str, Any],
    thresholds: dict[str, Any],
) -> dict[str, Any]:
    return {
        "id": check_id,
        "category": category,
        "name": name,
        "status": status,
        "severity": severity,
        "message": message,
        "evidence": evidence,
        "thresholds": thresholds,
    }


def _decode_data_uri(uri: str) -> tuple[str | None, bytes | None]:
    """Decode a ``data:...;base64,...`` URI into ``(mime_type, raw_bytes)``."""
    if not isinstance(uri, str) or not uri.startswith("data:"):
        return None, None
    header_and_data = uri[5:]
    comma_idx = header_and_data.find(",")
    if comma_idx < 0:
        return None, None
    header = header_and_data[:comma_idx]
    payload = header_and_data[comma_idx + 1 :]
    parts = [p.strip() for p in header.split(";") if p.strip()]
    mime: str | None = None
    is_base64 = False
    for p in parts:
        if p.lower() == "base64":
            is_base64 = True
        elif "/" in p and mime is None:
            mime = p.lower()
    if not is_base64:
        return mime, None
    try:
        raw = base64.b64decode(payload, validate=False)
    except Exception:
        return mime, None
    return mime, raw


def _get_buffer_bytes_cache(gltf: Mapping[str, Any]) -> dict[int, bytes]:
    cache: dict[int, bytes] = {}
    for idx, buf in enumerate(gltf.get("buffers", [])):
        uri = buf.get("uri")
        if isinstance(uri, str) and uri.startswith("data:"):
            _, raw = _decode_data_uri(uri)
            if raw is not None:
                cache[idx] = raw
    return cache


def _slice_buffer_view(
    gltf: Mapping[str, Any],
    bv_index: int,
    buffer_cache: Mapping[int, bytes],
) -> bytes | None:
    bvs = gltf.get("bufferViews", [])
    if bv_index < 0 or bv_index >= len(bvs):
        return None
    bv = bvs[bv_index]
    buf_idx = bv.get("buffer")
    if not _is_int(buf_idx) or buf_idx not in buffer_cache:
        return None
    raw = buffer_cache[buf_idx]
    raw_offset = bv.get("byteOffset", 0)
    raw_length = bv.get("byteLength", 0)
    if not _is_int(raw_offset) or not _is_int(raw_length):
        return None
    offset = int(raw_offset)
    length = int(raw_length)
    if offset < 0 or length < 0 or offset + length > len(raw):
        return None
    return raw[offset : offset + length]


def _read_weights_vec4(
    gltf: Mapping[str, Any],
    accessor_index: int,
    buffer_cache: Mapping[int, bytes],
) -> list[tuple[float, float, float, float]] | None:
    """Decode a glTF VEC4 WEIGHTS_* accessor from embedded buffer bytes if available."""
    accessors = gltf.get("accessors", [])
    if accessor_index < 0 or accessor_index >= len(accessors):
        return None
    acc = accessors[accessor_index]
    if acc.get("type") != "VEC4" or "bufferView" not in acc:
        return None
    comp_type = acc.get("componentType")
    if comp_type == _COMP_FLOAT:
        elem_fmt, elem_size, scale = "<4f", 16, 1.0
    elif comp_type == _COMP_UNSIGNED_BYTE:
        elem_fmt, elem_size, scale = "<4B", 4, 1.0 / 255.0
    elif comp_type == _COMP_UNSIGNED_SHORT:
        elem_fmt, elem_size, scale = "<4H", 8, 1.0 / 65535.0
    else:
        return None

    bv_idx = acc["bufferView"]
    bv = gltf["bufferViews"][bv_idx]
    bv_bytes = _slice_buffer_view(gltf, bv_idx, buffer_cache)
    if bv_bytes is None:
        return None

    raw_count = acc.get("count", 0)
    raw_acc_offset = acc.get("byteOffset", 0)
    raw_stride = bv.get("byteStride", elem_size)
    if not (_is_int(raw_count) and _is_int(raw_acc_offset) and _is_int(raw_stride)):
        return None
    count = int(raw_count)
    acc_offset = int(raw_acc_offset)
    stride = int(raw_stride)
    if stride < elem_size or acc_offset < 0:
        return None

    out: list[tuple[float, float, float, float]] = []
    for i in range(count):
        pos = acc_offset + i * stride
        if pos + elem_size > len(bv_bytes):
            return None
        w0, w1, w2, w3 = struct.unpack_from(elem_fmt, bv_bytes, pos)
        out.append((w0 * scale, w1 * scale, w2 * scale, w3 * scale))
    return out


# ---------------------------------------------------------------------------
# Category 1: structure
# ---------------------------------------------------------------------------


def _primitive_polygon_count(
    prim: Mapping[str, Any], accessors: Sequence[Mapping[str, Any]]
) -> tuple[int, bool]:
    """Return ``(triangle_count, is_triangle_mode)`` for a glTF primitive."""
    mode = prim.get("mode", _MODE_TRIANGLES)
    if mode not in (_MODE_TRIANGLES, _MODE_TRIANGLE_STRIP, _MODE_TRIANGLE_FAN):
        return 0, False

    if "indices" in prim:
        count = int(accessors[prim["indices"]].get("count", 0))
    else:
        attrs = prim.get("attributes", {})
        if "POSITION" in attrs:
            count = int(accessors[attrs["POSITION"]].get("count", 0))
        else:
            count = 0

    if mode == _MODE_TRIANGLES:
        return count // 3, True
    return max(0, count - 2), True


def _diagnose_structure(
    gltf: Mapping[str, Any],
    cfg: Mapping[str, Any],
    vrm_version: str,
    buffer_cache: Mapping[int, bytes],
) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    meshes = gltf.get("meshes", [])
    nodes = gltf.get("nodes", [])
    materials = gltf.get("materials", [])
    skins = gltf.get("skins", [])
    accessors = gltf.get("accessors", [])

    # 1. Polygon count
    mesh_poly_counts: list[int] = []
    total_primitives = 0
    non_triangle_primitives = 0
    for mesh in meshes:
        m_polys = 0
        for prim in mesh.get("primitives", []):
            total_primitives += 1
            tris, is_tri = _primitive_polygon_count(prim, accessors)
            if not is_tri:
                non_triangle_primitives += 1
            m_polys += tris
        mesh_poly_counts.append(m_polys)

    mesh_defined_polygons = sum(mesh_poly_counts)
    mesh_node_indices = [
        n["mesh"] for n in nodes if "mesh" in n and _is_int(n["mesh"])
    ]
    instanced_polygons = sum(mesh_poly_counts[m_idx] for m_idx in mesh_node_indices)
    effective_polygons = (
        instanced_polygons if mesh_node_indices else mesh_defined_polygons
    )

    poly_cfg = cfg["polygon_count"]
    status, severity = _evaluate_upper_thresholds(
        effective_polygons,
        warning_max=poly_cfg["warning_max"],
        error_max=poly_cfg["error_max"],
    )
    checks.append(
        _make_check(
            check_id="structure.polygon_count",
            category="structure",
            name="Total polygon count",
            status=status,
            severity=severity,
            message=(
                f"Total triangle count is {effective_polygons:,} "
                f"(warning > {poly_cfg['warning_max']}, error > {poly_cfg['error_max']})."
            ),
            evidence={
                "polygon_count": effective_polygons,
                "mesh_defined_polygons": mesh_defined_polygons,
                "instanced_polygons": instanced_polygons,
                "primitive_count": total_primitives,
                "non_triangle_primitives": non_triangle_primitives,
            },
            thresholds={
                "warning_max": poly_cfg["warning_max"],
                "error_max": poly_cfg["error_max"],
            },
        )
    )

    # 2. Mesh count
    mesh_count = len(meshes)
    mesh_cfg = cfg["mesh_count"]
    status, severity = _evaluate_upper_thresholds(
        mesh_count,
        warning_max=mesh_cfg["warning_max"],
        error_max=mesh_cfg["error_max"],
    )
    checks.append(
        _make_check(
            check_id="structure.mesh_count",
            category="structure",
            name="Mesh count",
            status=status,
            severity=severity,
            message=(
                f"Mesh count is {mesh_count} across {total_primitives} primitive(s) "
                f"(warning > {mesh_cfg['warning_max']}, error > {mesh_cfg['error_max']})."
            ),
            evidence={
                "mesh_count": mesh_count,
                "mesh_node_count": len(mesh_node_indices),
                "primitive_count": total_primitives,
            },
            thresholds={
                "warning_max": mesh_cfg["warning_max"],
                "error_max": mesh_cfg["error_max"],
            },
        )
    )

    # 3. Material count
    material_count = len(materials)
    used_mat_indices = {
        prim["material"]
        for mesh in meshes
        for prim in mesh.get("primitives", [])
        if "material" in prim
    }
    mat_cfg = cfg["material_count"]
    status, severity = _evaluate_upper_thresholds(
        material_count,
        warning_max=mat_cfg["warning_max"],
        error_max=mat_cfg["error_max"],
    )
    checks.append(
        _make_check(
            check_id="structure.material_count",
            category="structure",
            name="Material count",
            status=status,
            severity=severity,
            message=(
                f"Material count is {material_count} ({len(used_mat_indices)} used by meshes; "
                f"warning > {mat_cfg['warning_max']}, error > {mat_cfg['error_max']})."
            ),
            evidence={
                "material_count": material_count,
                "used_material_count": len(used_mat_indices),
            },
            thresholds={
                "warning_max": mat_cfg["warning_max"],
                "error_max": mat_cfg["error_max"],
            },
        )
    )

    # 4. Bone count
    skin_joint_nodes: set[int] = set()
    for skin in skins:
        for j in skin.get("joints", []):
            skin_joint_nodes.add(j)

    humanoid_bone_nodes: set[int] = set()
    exts = _as_dict(gltf.get("extensions"))
    if vrm_version == "1.0":
        hb = _as_dict(_as_dict(_as_dict(exts.get("VRMC_vrm")).get("humanoid")).get("humanBones"))
        if isinstance(hb, Mapping):
            for entry in hb.values():
                if isinstance(entry, Mapping) and _is_int(entry.get("node")):
                    humanoid_bone_nodes.add(int(entry["node"]))
    elif vrm_version == "0.x":
        hb_list = _as_list(_as_dict(_as_dict(exts.get("VRM")).get("humanoid")).get("humanBones"))
        if isinstance(hb_list, list):
            for entry in hb_list:
                if isinstance(entry, Mapping) and _is_int(entry.get("node")):
                    humanoid_bone_nodes.add(int(entry["node"]))

    bone_count = len(skin_joint_nodes) if skin_joint_nodes else len(humanoid_bone_nodes)
    bone_cfg = cfg["bone_count"]
    status, severity = _evaluate_upper_thresholds(
        bone_count,
        warning_max=bone_cfg["warning_max"],
        error_max=bone_cfg["error_max"],
    )
    checks.append(
        _make_check(
            check_id="structure.bone_count",
            category="structure",
            name="Bone count",
            status=status,
            severity=severity,
            message=(
                f"Bone count is {bone_count} "
                f"(skin joints: {len(skin_joint_nodes)}, humanoid bones: {len(humanoid_bone_nodes)}; "
                f"warning > {bone_cfg['warning_max']}, error > {bone_cfg['error_max']})."
            ),
            evidence={
                "bone_count": bone_count,
                "skin_joint_count": len(skin_joint_nodes),
                "humanoid_bone_count": len(humanoid_bone_nodes),
                "skin_count": len(skins),
                "total_node_count": len(nodes),
            },
            thresholds={
                "warning_max": bone_cfg["warning_max"],
                "error_max": bone_cfg["error_max"],
            },
        )
    )

    # 5. Max bone influences per vertex
    inf_cfg = cfg["max_bone_influences"]
    weight_eps = float(inf_cfg["weight_epsilon"])
    max_influences = 0
    max_attr_sets = 0
    skinned_primitives = 0
    measurement_modes: set[str] = set()

    for mesh in meshes:
        for prim in mesh.get("primitives", []):
            attrs = prim.get("attributes", {})
            weight_sets: dict[int, int] = {}
            joint_set_indices: set[int] = set()
            for a_name, a_idx in attrs.items():
                if a_name.startswith("WEIGHTS_"):
                    suffix = a_name[8:]
                    if suffix.isdigit():
                        weight_sets[int(suffix)] = a_idx
                elif a_name.startswith("JOINTS_"):
                    suffix = a_name[7:]
                    if suffix.isdigit():
                        joint_set_indices.add(int(suffix))

            all_set_ids = sorted(set(weight_sets.keys()) | joint_set_indices)
            if not all_set_ids:
                continue
            skinned_primitives += 1
            max_attr_sets = max(max_attr_sets, len(all_set_ids))

            decoded_sets: list[list[tuple[float, float, float, float]]] = []
            can_decode_all = bool(weight_sets) and (set(weight_sets.keys()) == set(all_set_ids))
            if can_decode_all:
                for set_id in all_set_ids:
                    vals = _read_weights_vec4(gltf, weight_sets[set_id], buffer_cache)
                    if vals is None:
                        can_decode_all = False
                        break
                    decoded_sets.append(vals)

            if can_decode_all and decoded_sets:
                measurement_modes.add("buffer_weights")
                v_count = min(len(s) for s in decoded_sets)
                for v_idx in range(v_count):
                    active = 0
                    for s in decoded_sets:
                        for w in s[v_idx]:
                            if abs(w) > weight_eps:
                                active += 1
                    if active > max_influences:
                        max_influences = active
            else:
                measurement_modes.add("attribute_sets")
                max_influences = max(max_influences, 4 * len(all_set_ids))

    status, severity = _evaluate_upper_thresholds(
        max_influences,
        warning_max=inf_cfg["warning_max"],
        error_max=inf_cfg["error_max"],
    )
    checks.append(
        _make_check(
            check_id="structure.max_bone_influences",
            category="structure",
            name="Max bone influences per vertex",
            status=status,
            severity=severity,
            message=(
                f"Maximum bone influences per vertex is {max_influences} "
                f"(max attribute sets: {max_attr_sets}; "
                f"warning > {inf_cfg['warning_max']}, error > {inf_cfg['error_max']})."
            ),
            evidence={
                "max_bone_influences": max_influences,
                "max_attribute_sets": max_attr_sets,
                "skinned_primitive_count": skinned_primitives,
                "measurement_modes": sorted(measurement_modes) if measurement_modes else ["none"],
            },
            thresholds={
                "warning_max": inf_cfg["warning_max"],
                "error_max": inf_cfg["error_max"],
                "weight_epsilon": weight_eps,
            },
        )
    )

    return checks

# ---------------------------------------------------------------------------
# Category 2: expressions
# ---------------------------------------------------------------------------


def _collect_mesh_morphs(gltf: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Enumerate all morph targets across all meshes with resolved names."""
    morphs: list[dict[str, Any]] = []
    for m_idx, mesh in enumerate(gltf.get("meshes", [])):
        prims = mesh.get("primitives", [])
        morph_count = max(
            (len(p.get("targets", [])) for p in prims if isinstance(p.get("targets"), list)),
            default=0,
        )
        if morph_count <= 0:
            continue
        mesh_target_names: list[Any] = []
        mesh_extras = mesh.get("extras")
        if isinstance(mesh_extras, Mapping) and isinstance(mesh_extras.get("targetNames"), list):
            mesh_target_names = mesh_extras["targetNames"]
        else:
            for p in prims:
                p_extras = p.get("extras")
                if isinstance(p_extras, Mapping) and isinstance(p_extras.get("targetNames"), list):
                    mesh_target_names = p_extras["targetNames"]
                    break
        mesh_name = mesh.get("name") if isinstance(mesh.get("name"), str) else f"mesh[{m_idx}]"
        for t_idx in range(morph_count):
            t_name = (
                mesh_target_names[t_idx]
                if t_idx < len(mesh_target_names) and isinstance(mesh_target_names[t_idx], str)
                else f"{mesh_name}.morph[{t_idx}]"
            )
            morphs.append(
                {
                    "mesh_index": m_idx,
                    "mesh_name": mesh_name,
                    "morph_index": t_idx,
                    "name": t_name,
                }
            )
    return morphs


def _diagnose_expressions(
    gltf: Mapping[str, Any],
    cfg: Mapping[str, Any],
    vrm_version: str,
) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    nodes = gltf.get("nodes", [])
    meshes = gltf.get("meshes", [])
    node_to_mesh: dict[int, int] = {
        n_idx: int(node["mesh"])
        for n_idx, node in enumerate(nodes)
        if "mesh" in node and _is_int(node["mesh"])
    }

    all_morphs = _collect_mesh_morphs(gltf)
    morph_key_to_info: dict[tuple[int, int], dict[str, Any]] = {
        (m["mesh_index"], m["morph_index"]): m for m in all_morphs
    }

    zero_eps = float(cfg["unused_morphs"]["zero_weight_epsilon"])
    assigned_presets: set[str] = set()
    defined_presets: set[str] = set()
    custom_expression_names: list[str] = []
    assigned_morph_keys: set[tuple[int, int]] = set()
    zero_weight_binds: list[dict[str, Any]] = []
    has_expressions_block = False

    exts = _as_dict(gltf.get("extensions"))
    if vrm_version == "1.0":
        expr = _as_dict(exts.get("VRMC_vrm")).get("expressions")
        if isinstance(expr, Mapping):
            has_expressions_block = True
            preset_map = expr.get("preset")
            if isinstance(preset_map, Mapping):
                for p_name, p_def in preset_map.items():
                    if not isinstance(p_def, Mapping):
                        continue
                    defined_presets.add(p_name)
                    active_bind = False
                    for bind in _as_list(p_def.get("morphTargetBinds")):
                        if not isinstance(bind, Mapping):
                            continue
                        n_idx = bind.get("node")
                        t_idx = bind.get("index")
                        weight = bind.get("weight", 0.0)
                        w_val = float(weight) if _is_number(weight) else 0.0
                        if _is_int(n_idx) and _is_int(t_idx) and n_idx in node_to_mesh:
                            key = (node_to_mesh[n_idx], int(t_idx))
                            if abs(w_val) > zero_eps:
                                assigned_morph_keys.add(key)
                                active_bind = True
                            else:
                                zero_weight_binds.append(
                                    {"expression": p_name, "mesh_index": key[0], "morph_index": key[1]}
                                )
                    if p_def.get("materialColorBinds") or p_def.get("textureTransformBinds"):
                        active_bind = True
                    if active_bind or p_name == "neutral":
                        assigned_presets.add(p_name)

            custom_map = expr.get("custom")
            if isinstance(custom_map, Mapping):
                for c_name, c_def in custom_map.items():
                    if not isinstance(c_def, Mapping):
                        continue
                    custom_expression_names.append(c_name)
                    for bind in _as_list(c_def.get("morphTargetBinds")):
                        if not isinstance(bind, Mapping):
                            continue
                        n_idx = bind.get("node")
                        t_idx = bind.get("index")
                        weight = bind.get("weight", 0.0)
                        w_val = float(weight) if _is_number(weight) else 0.0
                        if _is_int(n_idx) and _is_int(t_idx) and n_idx in node_to_mesh:
                            key = (node_to_mesh[n_idx], int(t_idx))
                            if abs(w_val) > zero_eps:
                                assigned_morph_keys.add(key)
                            else:
                                zero_weight_binds.append(
                                    {"expression": c_name, "mesh_index": key[0], "morph_index": key[1]}
                                )

    elif vrm_version == "0.x":
        bsm = _as_dict(exts.get("VRM")).get("blendShapeMaster")
        if isinstance(bsm, Mapping) and isinstance(bsm.get("blendShapeGroups"), list):
            has_expressions_block = True
            for grp in bsm["blendShapeGroups"]:
                if not isinstance(grp, Mapping):
                    continue
                raw_preset = str(grp.get("presetName", "unknown")).lower()
                canonical = _VRM0_PRESET_TO_VRM1.get(raw_preset)
                g_name = str(grp.get("name", raw_preset))
                if canonical is not None:
                    defined_presets.add(canonical)
                else:
                    custom_expression_names.append(g_name)
                active_bind = False
                for bind in _as_list(grp.get("binds")):
                    if not isinstance(bind, Mapping):
                        continue
                    m_idx = bind.get("mesh")
                    t_idx = bind.get("index")
                    weight = bind.get("weight", 0.0)
                    w_val = float(weight) if _is_number(weight) else 0.0
                    if _is_int(m_idx) and _is_int(t_idx):
                        key = (int(m_idx), int(t_idx))
                        if abs(w_val) > zero_eps:
                            assigned_morph_keys.add(key)
                            active_bind = True
                        else:
                            zero_weight_binds.append(
                                {"expression": g_name, "mesh_index": key[0], "morph_index": key[1]}
                            )
                if grp.get("materialValues"):
                    active_bind = True
                if canonical is not None and (active_bind or canonical == "neutral"):
                    assigned_presets.add(canonical)

    # 1. Required / recommended presets
    req_cfg = cfg["required_presets"]
    err_presets = list(req_cfg["error_if_missing"])
    warn_presets = list(req_cfg["warning_if_missing"])
    info_presets = list(req_cfg["info_if_missing"])

    missing_error = [p for p in err_presets if p not in assigned_presets]
    missing_warning = [p for p in warn_presets if p not in assigned_presets]
    missing_info = [p for p in info_presets if p not in assigned_presets]

    if missing_error:
        status, severity = "issue", "error"
        msg = f"Missing required expression preset(s): {', '.join(missing_error)}."
    elif missing_warning:
        status, severity = "issue", "warning"
        msg = f"Missing recommended expression preset(s): {', '.join(missing_warning)}."
    elif missing_info:
        status, severity = "issue", "info"
        msg = f"Optional expression preset(s) not assigned: {', '.join(missing_info)}."
    else:
        status, severity = "ok", "info"
        msg = (
            f"All required and recommended expression presets are assigned "
            f"({len(assigned_presets)} assigned)."
        )

    checks.append(
        _make_check(
            check_id="expressions.required_presets",
            category="expressions",
            name="Expression preset assignments",
            status=status,
            severity=severity,
            message=msg,
            evidence={
                "has_expressions": has_expressions_block,
                "assigned_preset_count": len(assigned_presets),
                "assigned_presets": sorted(assigned_presets),
                "defined_presets": sorted(defined_presets),
                "custom_expression_count": len(custom_expression_names),
                "missing_required_presets": missing_error,
                "missing_recommended_presets": missing_warning,
                "missing_optional_presets": missing_info,
            },
            thresholds={
                "error_if_missing": err_presets,
                "warning_if_missing": warn_presets,
                "info_if_missing": info_presets,
            },
        )
    )

    # Collect non-expression morph usage (animations & non-zero default weights)
    animation_used_morph_keys: set[tuple[int, int]] = set()
    for anim in gltf.get("animations", []):
        for ch in _as_list(anim.get("channels")):
            if not isinstance(ch, Mapping):
                continue
            target = ch.get("target")
            if (
                isinstance(target, Mapping)
                and target.get("path") == "weights"
                and _is_int(target.get("node"))
                and int(target["node"]) in node_to_mesh
            ):
                m_idx = node_to_mesh[int(target["node"])]
                for key in morph_key_to_info:
                    if key[0] == m_idx:
                        animation_used_morph_keys.add(key)

    default_weight_used_keys: set[tuple[int, int]] = set()
    for m_idx, mesh in enumerate(meshes):
        weights = mesh.get("weights")
        if isinstance(weights, list):
            for t_idx, w in enumerate(weights):
                if _is_number(w) and abs(float(w)) > zero_eps:
                    default_weight_used_keys.add((m_idx, t_idx))
    for node in nodes:
        if "mesh" in node and _is_int(node["mesh"]) and isinstance(node.get("weights"), list):
            m_idx = int(node["mesh"])
            for t_idx, w in enumerate(node["weights"]):
                if _is_number(w) and abs(float(w)) > zero_eps:
                    default_weight_used_keys.add((m_idx, t_idx))

    all_used_keys = assigned_morph_keys | animation_used_morph_keys | default_weight_used_keys
    unused_morph_list = [
        morph_key_to_info[key]
        for key in sorted(morph_key_to_info.keys())
        if key not in all_used_keys
    ]
    unassigned_morph_list = [
        morph_key_to_info[key]
        for key in sorted(morph_key_to_info.keys())
        if key not in assigned_morph_keys
    ]

    # 2. Unused morph targets
    unused_cfg = cfg["unused_morphs"]
    unused_count = len(unused_morph_list)
    status, severity = _evaluate_upper_thresholds(
        unused_count,
        warning_max=unused_cfg["warning_max"],
        error_max=unused_cfg["error_max"],
    )
    checks.append(
        _make_check(
            check_id="expressions.unused_morphs",
            category="expressions",
            name="Unused morph targets",
            status=status,
            severity=severity,
            message=(
                f"Found {unused_count} unused morph target(s) out of {len(all_morphs)} total "
                f"(zero-weight binds: {len(zero_weight_binds)}; "
                f"warning > {unused_cfg['warning_max']}, error > {unused_cfg['error_max']})."
            ),
            evidence={
                "total_morph_count": len(all_morphs),
                "unused_morph_count": unused_count,
                "zero_weight_bind_count": len(zero_weight_binds),
                "unused_morph_names": [m["name"] for m in unused_morph_list],
                "zero_weight_binds": zero_weight_binds,
            },
            thresholds={
                "warning_max": unused_cfg["warning_max"],
                "error_max": unused_cfg["error_max"],
                "zero_weight_epsilon": zero_eps,
            },
        )
    )

    # 3. Unassigned morph targets (not used by any VRM expression assignment)
    unass_cfg = cfg["unassigned_morphs"]
    unass_count = len(unassigned_morph_list)
    status, severity = _evaluate_upper_thresholds(
        unass_count,
        info_max=unass_cfg["info_max"],
        warning_max=unass_cfg["warning_max"],
        error_max=unass_cfg["error_max"],
    )
    checks.append(
        _make_check(
            check_id="expressions.unassigned_morphs",
            category="expressions",
            name="Morph targets not used by any expression assignment",
            status=status,
            severity=severity,
            message=(
                f"Found {unass_count} morph target(s) not bound to any VRM expression "
                f"out of {len(all_morphs)} total "
                f"(info > {unass_cfg['info_max']}, warning > {unass_cfg['warning_max']}, "
                f"error > {unass_cfg['error_max']})."
            ),
            evidence={
                "total_morph_count": len(all_morphs),
                "assigned_morph_count": len(assigned_morph_keys & set(morph_key_to_info.keys())),
                "unassigned_morph_count": unass_count,
                "unassigned_morph_names": [m["name"] for m in unassigned_morph_list],
            },
            thresholds={
                "info_max": unass_cfg["info_max"],
                "warning_max": unass_cfg["warning_max"],
                "error_max": unass_cfg["error_max"],
            },
        )
    )

    return checks


# ---------------------------------------------------------------------------
# Category 3: spring_bone
# ---------------------------------------------------------------------------


def _collect_subtree_nodes(
    nodes: Sequence[Mapping[str, Any]], root_indices: Sequence[int]
) -> set[int]:
    visited: set[int] = set()
    stack = [idx for idx in root_indices if 0 <= idx < len(nodes)]
    while stack:
        cur = stack.pop()
        if cur in visited:
            continue
        visited.add(cur)
        for child in nodes[cur].get("children", []):
            if _is_int(child) and child not in visited:
                stack.append(int(child))
    return visited


def _diagnose_spring_bone(
    gltf: Mapping[str, Any],
    cfg: Mapping[str, Any],
    vrm_version: str,
) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    exts = _as_dict(gltf.get("extensions"))
    nodes = gltf.get("nodes", [])

    source = "none"
    spring_chain_count = 0
    collider_count = 0
    collider_group_count = 0
    springs_without_colliders = 0
    joint_count = 0
    unique_joint_nodes: set[int] = set()

    if isinstance(exts.get("VRMC_springBone"), Mapping):
        source = "VRMC_springBone"
        sb = exts["VRMC_springBone"]
        springs = _as_list(sb.get("springs")) if isinstance(sb.get("springs"), list) else []
        colliders = _as_list(sb.get("colliders")) if isinstance(sb.get("colliders"), list) else []
        cgroups = sb.get("colliderGroups", []) if isinstance(sb.get("colliderGroups"), list) else []

        spring_chain_count = len(springs)
        collider_count = len(colliders)
        collider_group_count = len(cgroups)

        for sp in springs:
            if not isinstance(sp, Mapping):
                continue
            joints = _as_list(sp.get("joints")) if isinstance(sp.get("joints"), list) else []
            joint_count += len(joints)
            for j in joints:
                if isinstance(j, Mapping) and _is_int(j.get("node")):
                    unique_joint_nodes.add(int(j["node"]))
            sp_cgs = sp.get("colliderGroups", [])
            if not isinstance(sp_cgs, list) or len(sp_cgs) == 0:
                springs_without_colliders += 1

    elif vrm_version == "0.x":
        sec = _as_dict(exts.get("VRM")).get("secondaryAnimation")
        if isinstance(sec, Mapping):
            source = "VRM.secondaryAnimation"
            bgroups = sec.get("boneGroups", []) if isinstance(sec.get("boneGroups"), list) else []
            cgroups = (
                sec.get("colliderGroups", [])
                if isinstance(sec.get("colliderGroups"), list)
                else []
            )
            spring_chain_count = len(bgroups)
            collider_group_count = len(cgroups)
            for cg in cgroups:
                if isinstance(cg, Mapping) and isinstance(cg.get("colliders"), list):
                    collider_count += len(cg["colliders"])
            for bg in bgroups:
                if not isinstance(bg, Mapping):
                    continue
                roots = (
                    [int(b) for b in _as_list(bg.get("bones")) if _is_int(b)]
                    if isinstance(bg.get("bones"), list)
                    else []
                )
                subtree = _collect_subtree_nodes(nodes, roots)
                joint_count += len(subtree)
                unique_joint_nodes.update(subtree)
                bg_cgs = bg.get("colliderGroups", [])
                if not isinstance(bg_cgs, list) or len(bg_cgs) == 0:
                    springs_without_colliders += 1

    has_spring_bone = spring_chain_count > 0

    # 1. Presence
    pres_cfg = cfg["presence"]
    if has_spring_bone:
        status, severity = "ok", "info"
        msg = f"SpringBone configured ({spring_chain_count} chain(s) via {source})."
    else:
        status, severity = "issue", pres_cfg["missing_severity"]
        msg = "No SpringBone chains configured."
    checks.append(
        _make_check(
            check_id="spring_bone.presence",
            category="spring_bone",
            name="SpringBone presence",
            status=status,
            severity=severity,
            message=msg,
            evidence={
                "has_spring_bone": has_spring_bone,
                "spring_chain_count": spring_chain_count,
                "source": source,
            },
            thresholds={"missing_severity": pres_cfg["missing_severity"]},
        )
    )

    # 2. Colliders
    col_cfg = cfg["colliders"]
    if has_spring_bone and collider_count == 0:
        status, severity = "issue", col_cfg["missing_when_springs_present_severity"]
        msg = (
            f"SpringBone has {spring_chain_count} chain(s) but 0 colliders "
            "(risk of hair/clothing clipping)."
        )
    else:
        status, severity = _evaluate_upper_thresholds(
            collider_count,
            warning_max=col_cfg["warning_max"],
            error_max=col_cfg["error_max"],
        )
        msg = (
            f"SpringBone collider count is {collider_count} across {collider_group_count} group(s) "
            f"(warning > {col_cfg['warning_max']}, error > {col_cfg['error_max']})."
        )
    checks.append(
        _make_check(
            check_id="spring_bone.colliders",
            category="spring_bone",
            name="SpringBone colliders",
            status=status,
            severity=severity,
            message=msg,
            evidence={
                "has_spring_bone": has_spring_bone,
                "collider_count": collider_count,
                "collider_group_count": collider_group_count,
                "springs_without_colliders": springs_without_colliders,
            },
            thresholds={
                "missing_when_springs_present_severity": col_cfg[
                    "missing_when_springs_present_severity"
                ],
                "warning_max": col_cfg["warning_max"],
                "error_max": col_cfg["error_max"],
            },
        )
    )

    # 3. Joint count
    jt_cfg = cfg["joint_count"]
    status, severity = _evaluate_upper_thresholds(
        joint_count,
        warning_max=jt_cfg["warning_max"],
        error_max=jt_cfg["error_max"],
    )
    checks.append(
        _make_check(
            check_id="spring_bone.joint_count",
            category="spring_bone",
            name="SpringBone joint count",
            status=status,
            severity=severity,
            message=(
                f"SpringBone joint count is {joint_count} ({len(unique_joint_nodes)} unique node(s); "
                f"warning > {jt_cfg['warning_max']}, error > {jt_cfg['error_max']})."
            ),
            evidence={
                "joint_count": joint_count,
                "unique_joint_nodes": len(unique_joint_nodes),
                "spring_chain_count": spring_chain_count,
            },
            thresholds={
                "warning_max": jt_cfg["warning_max"],
                "error_max": jt_cfg["error_max"],
            },
        )
    )

    return checks

# ---------------------------------------------------------------------------
# Category 4: textures
# ---------------------------------------------------------------------------


def _parse_image_header(raw: bytes) -> tuple[int | None, int | None, str | None]:
    """Parse ``(width, height, mime_type)`` from PNG/JPEG/WebP/GIF/BMP header bytes."""
    n = len(raw)
    # PNG
    if n >= 24 and raw[:8] == b"\x89PNG\r\n\x1a\n" and raw[12:16] == b"IHDR":
        w, h = struct.unpack(">II", raw[16:24])
        return int(w), int(h), "image/png"

    # GIF
    if n >= 10 and raw[:6] in (b"GIF87a", b"GIF89a"):
        w, h = struct.unpack("<HH", raw[6:10])
        return int(w), int(h), "image/gif"

    # BMP
    if n >= 26 and raw[:2] == b"BM":
        w, h = struct.unpack("<ii", raw[18:26])
        return abs(int(w)), abs(int(h)), "image/bmp"

    # WebP
    if n >= 16 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        chunk = raw[12:16]
        if chunk == b"VP8X" and n >= 30:
            w = 1 + int.from_bytes(raw[24:27], "little")
            h = 1 + int.from_bytes(raw[27:30], "little")
            return w, h, "image/webp"
        if chunk == b"VP8L" and n >= 25 and raw[20] == 0x2F:
            bits = struct.unpack("<I", raw[21:25])[0]
            w = (bits & 0x3FFF) + 1
            h = ((bits >> 14) & 0x3FFF) + 1
            return w, h, "image/webp"
        if chunk == b"VP8 " and n >= 30 and raw[23:26] == b"\x9d\x01\x2a":
            w = struct.unpack("<H", raw[26:28])[0] & 0x3FFF
            h = struct.unpack("<H", raw[28:30])[0] & 0x3FFF
            return w, h, "image/webp"
        return None, None, "image/webp"

    # JPEG
    if n >= 4 and raw[:2] == b"\xff\xd8":
        pos = 2
        sof_markers = {
            0xC0, 0xC1, 0xC2, 0xC3,
            0xC5, 0xC6, 0xC7,
            0xC9, 0xCA, 0xCB,
            0xCD, 0xCE, 0xCF,
        }
        while pos + 1 < n:
            if raw[pos] != 0xFF:
                pos += 1
                continue
            while pos < n and raw[pos] == 0xFF:
                pos += 1
            if pos >= n:
                break
            marker = raw[pos]
            pos += 1
            if marker == 0xD9 or marker == 0xDA:  # EOI or SOS
                break
            if marker == 0x01 or (0xD0 <= marker <= 0xD7):  # standalone markers
                continue
            if pos + 2 > n:
                break
            seg_len = struct.unpack(">H", raw[pos : pos + 2])[0]
            if seg_len < 2 or pos + seg_len > n:
                break
            if marker in sof_markers and seg_len >= 7:
                h, w = struct.unpack(">HH", raw[pos + 3 : pos + 7])
                return int(w), int(h), "image/jpeg"
            pos += seg_len
        return None, None, "image/jpeg"

    return None, None, None


def _normalize_mime(raw_mime: str | None) -> str | None:
    if not isinstance(raw_mime, str) or not raw_mime.strip():
        return None
    m = raw_mime.strip().lower()
    if m == "image/jpg":
        return "image/jpeg"
    if "/" not in m:
        ext_key = "." + m.lstrip(".")
        return _EXT_TO_MIME.get(ext_key, f"image/{m}")
    return m


def _is_power_of_two(val: int) -> bool:
    return val > 0 and (val & (val - 1)) == 0


def _inspect_images(
    gltf: Mapping[str, Any], buffer_cache: Mapping[int, bytes]
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for idx, img in enumerate(gltf.get("images", [])):
        name = img.get("name") if isinstance(img.get("name"), str) else f"image[{idx}]"
        mime = _normalize_mime(img.get("mimeType"))
        width: int | None = None
        height: int | None = None
        dim_source = "unknown"

        uri = img.get("uri")
        raw_bytes: bytes | None = None
        if isinstance(uri, str) and uri.startswith("data:"):
            uri_mime, raw_bytes = _decode_data_uri(uri)
            if mime is None and uri_mime is not None:
                mime = _normalize_mime(uri_mime)
        elif "bufferView" in img and _is_int(img["bufferView"]):
            raw_bytes = _slice_buffer_view(gltf, int(img["bufferView"]), buffer_cache)

        if raw_bytes is not None:
            pw, ph, pmime = _parse_image_header(raw_bytes)
            if pw is not None and ph is not None:
                width, height = pw, ph
                dim_source = "embedded_header"
            if mime is None and pmime is not None:
                mime = pmime

        extras = img.get("extras") if isinstance(img.get("extras"), Mapping) else {}
        if width is None or height is None:
            ew = extras.get("width")
            eh = extras.get("height")
            if _is_int(ew) and _is_int(eh) and ew > 0 and eh > 0:
                width, height = int(ew), int(eh)
                dim_source = "extras"
            else:
                dims = extras.get("dimensions")
                if (
                    isinstance(dims, list)
                    and len(dims) == 2
                    and _is_int(dims[0])
                    and _is_int(dims[1])
                    and dims[0] > 0
                    and dims[1] > 0
                ):
                    width, height = int(dims[0]), int(dims[1])
                    dim_source = "extras"
                elif (
                    _is_int(img.get("width"))
                    and _is_int(img.get("height"))
                    and img["width"] > 0
                    and img["height"] > 0
                ):
                    width, height = int(img["width"]), int(img["height"])
                    dim_source = "image_fields"

        if mime is None:
            if isinstance(uri, str) and not uri.startswith("data:"):
                ext = Path(uri.split("?")[0]).suffix.lower()
                if ext in _EXT_TO_MIME:
                    mime = _EXT_TO_MIME[ext]
            if mime is None:
                mime = _normalize_mime(extras.get("mimeType") or extras.get("format"))

        results.append(
            {
                "index": idx,
                "name": name,
                "width": width,
                "height": height,
                "dim_source": dim_source,
                "mime_type": mime if mime is not None else "unknown",
            }
        )
    return results


def _diagnose_textures(
    gltf: Mapping[str, Any],
    cfg: Mapping[str, Any],
    buffer_cache: Mapping[int, bytes],
) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    images = _inspect_images(gltf, buffer_cache)
    total_images = len(images)
    measured = [im for im in images if im["width"] is not None and im["height"] is not None]
    unknown_dim_count = total_images - len(measured)

    # 1. Non-power-of-two dimensions
    npot_images = [
        {
            "index": im["index"],
            "name": im["name"],
            "width": im["width"],
            "height": im["height"],
        }
        for im in measured
        if not (_is_power_of_two(im["width"]) and _is_power_of_two(im["height"]))
    ]
    npot_cfg = cfg["non_power_of_two"]
    status, severity = _evaluate_upper_thresholds(
        len(npot_images),
        warning_max=npot_cfg["warning_max"],
        error_max=npot_cfg["error_max"],
    )
    checks.append(
        _make_check(
            check_id="textures.non_power_of_two",
            category="textures",
            name="Non-power-of-two texture dimensions",
            status=status,
            severity=severity,
            message=(
                f"Found {len(npot_images)} non-power-of-two texture(s) among "
                f"{len(measured)} measured image(s) (total: {total_images}, "
                f"unknown dimensions: {unknown_dim_count})."
            ),
            evidence={
                "total_images": total_images,
                "measured_images": len(measured),
                "unknown_dimension_images": unknown_dim_count,
                "npot_count": len(npot_images),
                "npot_images": npot_images,
            },
            thresholds={
                "warning_max": npot_cfg["warning_max"],
                "error_max": npot_cfg["error_max"],
            },
        )
    )

    # 2. Oversized textures
    ov_cfg = cfg["oversized"]
    w_dim = ov_cfg["warning_max_dimension"]
    e_dim = ov_cfg["error_max_dimension"]
    oversized_images: list[dict[str, Any]] = []
    max_dim_found = 0
    warn_ov_count = 0
    err_ov_count = 0

    for im in measured:
        md = max(im["width"], im["height"])
        if md > max_dim_found:
            max_dim_found = md
        im_status, im_sev = _evaluate_upper_thresholds(
            md, warning_max=w_dim, error_max=e_dim
        )
        if im_status == "issue":
            if im_sev == "error":
                err_ov_count += 1
            elif im_sev == "warning":
                warn_ov_count += 1
            oversized_images.append(
                {
                    "index": im["index"],
                    "name": im["name"],
                    "width": im["width"],
                    "height": im["height"],
                    "max_dimension": md,
                    "severity": im_sev,
                }
            )

    if err_ov_count > 0:
        status, severity = "issue", "error"
    elif warn_ov_count > 0:
        status, severity = "issue", "warning"
    else:
        status, severity = "ok", "info"

    checks.append(
        _make_check(
            check_id="textures.oversized",
            category="textures",
            name="Oversized textures",
            status=status,
            severity=severity,
            message=(
                f"Max texture dimension is {max_dim_found}px; "
                f"{err_ov_count} error-level (> {_fmt_bound(e_dim, 'px')}), "
                f"{warn_ov_count} warning-level (> {_fmt_bound(w_dim, 'px')})."
            ),
            evidence={
                "total_images": total_images,
                "measured_images": len(measured),
                "unknown_dimension_images": unknown_dim_count,
                "max_dimension_found": max_dim_found,
                "error_oversized_count": err_ov_count,
                "warning_oversized_count": warn_ov_count,
                "oversized_images": oversized_images,
            },
            thresholds={
                "warning_max_dimension": w_dim,
                "error_max_dimension": e_dim,
            },
        )
    )

    # 3. Format skew
    fmt_cfg = cfg["format_skew"]
    allowed_set = {f.lower() for f in fmt_cfg["allowed_formats"]}
    counts = Counter(im["mime_type"] for im in images)
    known_counts = {k: v for k, v in counts.items() if k != "unknown"}
    unknown_count = counts.get("unknown", 0)
    non_standard = sorted(k for k in known_counts if k not in allowed_set)

    dominant_format: str | None = None
    dominant_count = 0
    dominant_ratio = 0.0
    if known_counts:
        dominant_format, dominant_count = max(
            known_counts.items(), key=lambda kv: (kv[1], kv[0])
        )
        dominant_ratio = round(dominant_count / total_images, 4) if total_images > 0 else 0.0

    triggered_reasons: list[tuple[str, str]] = []
    if non_standard:
        triggered_reasons.append(
            (
                fmt_cfg["non_standard_severity"],
                f"non-standard image format(s): {', '.join(non_standard)}",
            )
        )
    if unknown_count > 0:
        triggered_reasons.append(
            (
                fmt_cfg["unknown_format_severity"],
                f"{unknown_count} image(s) with undetermined format",
            )
        )
    min_for_skew = int(fmt_cfg["min_images_for_skew"])
    w_ratio = fmt_cfg["warning_dominant_ratio"]
    e_ratio = fmt_cfg["error_dominant_ratio"]
    if total_images >= min_for_skew and dominant_format is not None:
        if e_ratio is not None and dominant_ratio > e_ratio:
            triggered_reasons.append(
                (
                    "error",
                    f"format skew: {dominant_format} accounts for {dominant_ratio:.0%} "
                    f"({dominant_count}/{total_images}, error > {e_ratio:.0%})",
                )
            )
        elif w_ratio is not None and dominant_ratio > w_ratio:
            triggered_reasons.append(
                (
                    fmt_cfg["skew_severity"],
                    f"format skew: {dominant_format} accounts for {dominant_ratio:.0%} "
                    f"({dominant_count}/{total_images}, threshold > {w_ratio:.0%})",
                )
            )

    if triggered_reasons:
        status = "issue"
        severity = max(triggered_reasons, key=lambda r: SEVERITY_RANK[r[0]])[0]
        msg = "Texture format issues: " + "; ".join(r[1] for r in triggered_reasons) + "."
    else:
        status, severity = "ok", "info"
        msg = (
            f"Texture format distribution is healthy across {total_images} image(s) "
            f"({dict(sorted(counts.items()))})."
        )

    checks.append(
        _make_check(
            check_id="textures.format_skew",
            category="textures",
            name="Texture format distribution and skew",
            status=status,
            severity=severity,
            message=msg,
            evidence={
                "total_images": total_images,
                "format_counts": dict(sorted(counts.items())),
                "unique_format_count": len(known_counts),
                "dominant_format": dominant_format,
                "dominant_count": dominant_count,
                "dominant_ratio": dominant_ratio,
                "non_standard_formats": non_standard,
                "unknown_format_count": unknown_count,
            },
            thresholds={
                "allowed_formats": list(fmt_cfg["allowed_formats"]),
                "non_standard_severity": fmt_cfg["non_standard_severity"],
                "unknown_format_severity": fmt_cfg["unknown_format_severity"],
                "min_images_for_skew": min_for_skew,
                "warning_dominant_ratio": w_ratio,
                "error_dominant_ratio": e_ratio,
                "skew_severity": fmt_cfg["skew_severity"],
            },
        )
    )

    return checks


# ---------------------------------------------------------------------------
# Category 5: meta
# ---------------------------------------------------------------------------


def _extract_canonical_meta(
    gltf: Mapping[str, Any], vrm_version: str
) -> tuple[bool, dict[str, Any], str | None]:
    """Extract normalized VRM 1.0-shaped metadata dict.

    Returns ``(has_meta, canonical_meta, vrm0_license_name)``.
    """
    exts = _as_dict(gltf.get("extensions"))
    if vrm_version == "1.0":
        raw = _as_dict(exts.get("VRMC_vrm")).get("meta")
        if not isinstance(raw, Mapping):
            return False, {}, None
        return True, copy.deepcopy(dict(raw)), None

    if vrm_version == "0.x":
        raw = _as_dict(exts.get("VRM")).get("meta")
        if not isinstance(raw, Mapping):
            return False, {}, None
        canonical: dict[str, Any] = {}
        if "title" in raw:
            canonical["name"] = raw["title"]
        if "author" in raw:
            a = raw["author"]
            canonical["authors"] = [a] if isinstance(a, str) and a.strip() else []
        if "version" in raw:
            canonical["version"] = raw["version"]
        if "otherLicenseUrl" in raw:
            canonical["licenseUrl"] = raw["otherLicenseUrl"]

        allowed_user = raw.get("allowedUserName")
        if isinstance(allowed_user, str):
            u_map = {
                "OnlyAuthor": "onlyAuthor",
                "ExplicitlyLicensedPerson": "onlySeparatelyLicensedPerson",
                "Everyone": "everyone",
            }
            if allowed_user in u_map:
                canonical["avatarPermission"] = u_map[allowed_user]

        comm = raw.get("commercialUssageName", raw.get("commercialUsageName"))
        if isinstance(comm, str):
            canonical["commercialUsage"] = (
                "personalNonProfit" if comm == "Disallow" else "corporation"
            )

        viol = raw.get("violentUssageName", raw.get("violentUsageName"))
        if isinstance(viol, str):
            canonical["allowExcessivelyViolentUsage"] = viol != "Disallow"

        sex = raw.get("sexualUssageName", raw.get("sexualUsageName"))
        if isinstance(sex, str):
            canonical["allowExcessivelySexualUsage"] = sex != "Disallow"

        lic_name = raw.get("licenseName") if isinstance(raw.get("licenseName"), str) else None
        return True, canonical, lic_name

    return False, {}, None


def _is_nonempty_meta_value(value: Any) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, list):
        return any(isinstance(v, str) and bool(v.strip()) for v in value)
    return value is not None


def _diagnose_meta(
    gltf: Mapping[str, Any],
    cfg: Mapping[str, Any],
    vrm_version: str,
) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    has_meta, meta, vrm0_license_name = _extract_canonical_meta(gltf, vrm_version)

    # 1. Required fields
    req_cfg = cfg["required_fields"]
    req_fields = list(req_cfg["required"])
    rec_fields = list(req_cfg["recommended"])

    missing_req = [
        f for f in req_fields if not (has_meta and _is_nonempty_meta_value(meta.get(f)))
    ]
    missing_rec = [
        f for f in rec_fields if not (has_meta and _is_nonempty_meta_value(meta.get(f)))
    ]
    present_fields = sorted(k for k, v in meta.items() if _is_nonempty_meta_value(v))

    if missing_req:
        status, severity = "issue", req_cfg["missing_required_severity"]
        msg = (
            "VRM meta block is missing entirely."
            if not has_meta
            else f"Missing required meta field(s): {', '.join(missing_req)}."
        )
    elif missing_rec:
        status, severity = "issue", req_cfg["missing_recommended_severity"]
        msg = f"Missing recommended meta field(s): {', '.join(missing_rec)}."
    else:
        status, severity = "ok", "info"
        msg = f"All required and recommended meta fields are present ({len(present_fields)} populated)."

    checks.append(
        _make_check(
            check_id="meta.required_fields",
            category="meta",
            name="Required metadata fields",
            status=status,
            severity=severity,
            message=msg,
            evidence={
                "has_meta": has_meta,
                "vrm_version": vrm_version,
                "missing_required_count": len(missing_req),
                "missing_required_fields": missing_req,
                "missing_recommended_count": len(missing_rec),
                "missing_recommended_fields": missing_rec,
                "present_fields": present_fields,
            },
            thresholds={
                "required": req_fields,
                "recommended": rec_fields,
                "missing_required_severity": req_cfg["missing_required_severity"],
                "missing_recommended_severity": req_cfg["missing_recommended_severity"],
            },
        )
    )

    # 2. licenseUrl presence
    lic_cfg = cfg["license_url"]
    raw_url = meta.get("licenseUrl") if has_meta else None
    url_str = raw_url.strip() if isinstance(raw_url, str) else ""
    has_license_url = bool(url_str)
    valid_scheme = url_str.startswith(("http://", "https://")) if has_license_url else False

    if not has_license_url:
        if (
            vrm_version == "0.x"
            and vrm0_license_name
            and vrm0_license_name.lower() != "other"
        ):
            status, severity = "ok", "info"
            msg = f"VRM 0.x built-in license specified ({vrm0_license_name}); otherLicenseUrl not required."
        else:
            status, severity = "issue", lic_cfg["missing_severity"]
            msg = "Missing meta.licenseUrl."
    elif lic_cfg["require_http_scheme"] and not valid_scheme:
        status, severity = "issue", lic_cfg["invalid_scheme_severity"]
        msg = f"meta.licenseUrl does not start with http:// or https:// ({url_str!r})."
    else:
        status, severity = "ok", "info"
        msg = f"meta.licenseUrl is present ({url_str})."

    checks.append(
        _make_check(
            check_id="meta.license_url",
            category="meta",
            name="Metadata licenseUrl presence",
            status=status,
            severity=severity,
            message=msg,
            evidence={
                "has_meta": has_meta,
                "has_license_url": has_license_url,
                "license_url": url_str if has_license_url else None,
                "valid_url_scheme": valid_scheme,
                "vrm0_license_name": vrm0_license_name,
            },
            thresholds={
                "missing_severity": lic_cfg["missing_severity"],
                "invalid_scheme_severity": lic_cfg["invalid_scheme_severity"],
                "require_http_scheme": lic_cfg["require_http_scheme"],
            },
        )
    )

    # 3. Restrictive settings
    res_cfg = cfg["restrictive_settings"]
    usage_hits: dict[str, Any] = {}
    content_hits: dict[str, Any] = {}

    if has_meta:
        for field, restrictive_vals in res_cfg["usage_restrictions"].items():
            if field in meta:
                val = meta[field]
                if any(val == rv and type(val) is type(rv) for rv in restrictive_vals):
                    usage_hits[field] = val
        for field, restrictive_vals in res_cfg["content_restrictions"].items():
            if field in meta:
                val = meta[field]
                if any(val == rv and type(val) is type(rv) for rv in restrictive_vals):
                    content_hits[field] = val

    usage_count = len(usage_hits)
    content_count = len(content_hits)
    status, severity = _evaluate_upper_thresholds(
        usage_count,
        info_max=res_cfg["usage_info_max"],
        warning_max=res_cfg["usage_warning_max"],
        error_max=res_cfg["usage_error_max"],
    )
    if not has_meta:
        msg = "No VRM meta block present to evaluate license restrictions."
    elif usage_count == 0:
        msg = (
            f"No restrictive usage/redistribution settings detected "
            f"(content policy flags: {content_count})."
        )
    else:
        msg = (
            f"Detected {usage_count} restrictive usage setting(s): "
            f"{', '.join(f'{k}={v!r}' for k, v in sorted(usage_hits.items()))}."
        )

    checks.append(
        _make_check(
            check_id="meta.restrictive_settings",
            category="meta",
            name="Restrictive license/permission settings",
            status=status,
            severity=severity,
            message=msg,
            evidence={
                "has_meta": has_meta,
                "usage_restriction_count": usage_count,
                "usage_restrictions": usage_hits,
                "content_restriction_count": content_count,
                "content_restrictions": content_hits,
                "total_restriction_count": usage_count + content_count,
            },
            thresholds={
                "usage_info_max": res_cfg["usage_info_max"],
                "usage_warning_max": res_cfg["usage_warning_max"],
                "usage_error_max": res_cfg["usage_error_max"],
            },
        )
    )

    return checks

# ---------------------------------------------------------------------------
# Category 6: other
# ---------------------------------------------------------------------------


def _diagnose_other(
    gltf: Mapping[str, Any],
    cfg: Mapping[str, Any],
    vrm_version: str,
) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    nodes = gltf.get("nodes", [])
    meshes = gltf.get("meshes", [])
    materials = gltf.get("materials", [])
    skins = gltf.get("skins", [])
    scenes = gltf.get("scenes", [])
    animations = gltf.get("animations", [])
    exts = _as_dict(gltf.get("extensions"))

    # 1. Twist bones presence
    tw_cfg = cfg["twist_bones"]
    patterns = [p.lower() for p in tw_cfg["name_patterns"]]
    roll_constraint_nodes: list[int] = []
    name_matched_nodes: list[int] = []

    for n_idx, node in enumerate(nodes):
        n_exts = node.get("extensions")
        if isinstance(n_exts, Mapping):
            nc = n_exts.get("VRMC_node_constraint")
            if isinstance(nc, Mapping):
                constraint = nc.get("constraint")
                if isinstance(constraint, Mapping) and isinstance(constraint.get("roll"), Mapping):
                    roll_constraint_nodes.append(n_idx)
        n_name = node.get("name")
        if isinstance(n_name, str):
            low = n_name.lower()
            if any(pat in low for pat in patterns):
                name_matched_nodes.append(n_idx)

    twist_indices = sorted(set(roll_constraint_nodes) | set(name_matched_nodes))
    has_twist = len(twist_indices) > 0
    if has_twist:
        status, severity = "ok", "info"
        msg = (
            f"Detected {len(twist_indices)} twist bone(s) "
            f"(roll constraints: {len(roll_constraint_nodes)}, name matches: {len(name_matched_nodes)})."
        )
    else:
        status, severity = "issue", tw_cfg["missing_severity"]
        msg = "No twist bones or VRMC_node_constraint roll bones detected."

    checks.append(
        _make_check(
            check_id="other.twist_bones",
            category="other",
            name="Twist bone presence",
            status=status,
            severity=severity,
            message=msg,
            evidence={
                "has_twist_bones": has_twist,
                "twist_bone_count": len(twist_indices),
                "roll_constraint_node_count": len(roll_constraint_nodes),
                "name_matched_node_count": len(name_matched_nodes),
                "twist_bone_names": [
                    nodes[i].get("name", f"node[{i}]") for i in twist_indices
                ],
            },
            thresholds={
                "missing_severity": tw_cfg["missing_severity"],
                "name_patterns": list(tw_cfg["name_patterns"]),
            },
        )
    )

    # 2. firstPerson annotations
    fp_cfg = cfg["first_person"]
    has_first_person = False
    annotation_count = 0
    annotation_type_counts: Counter[str] = Counter()

    if vrm_version == "1.0":
        fp = _as_dict(exts.get("VRMC_vrm")).get("firstPerson")
        if isinstance(fp, Mapping):
            has_first_person = True
            annos = fp.get("meshAnnotations", [])
            if isinstance(annos, list):
                for a in annos:
                    if isinstance(a, Mapping):
                        annotation_count += 1
                        atype = str(a.get("type", "unknown"))
                        annotation_type_counts[atype] += 1
    elif vrm_version == "0.x":
        fp = _as_dict(exts.get("VRM")).get("firstPerson")
        if isinstance(fp, Mapping):
            has_first_person = True
            annos = fp.get("meshAnnotations", [])
            if isinstance(annos, list):
                for a in annos:
                    if isinstance(a, Mapping):
                        annotation_count += 1
                        atype = str(a.get("firstPersonFlag", "unknown"))
                        annotation_type_counts[atype] += 1

    if annotation_count > 0:
        status, severity = "ok", "info"
        msg = (
            f"firstPerson has {annotation_count} mesh annotation(s) "
            f"({dict(sorted(annotation_type_counts.items()))})."
        )
    else:
        status, severity = "issue", fp_cfg["missing_severity"]
        msg = "No firstPerson meshAnnotations defined."

    checks.append(
        _make_check(
            check_id="other.first_person",
            category="other",
            name="firstPerson annotations",
            status=status,
            severity=severity,
            message=msg,
            evidence={
                "has_first_person": has_first_person,
                "annotation_count": annotation_count,
                "annotation_type_counts": dict(sorted(annotation_type_counts.items())),
                "has_third_person_only": (
                    annotation_type_counts.get("thirdPersonOnly", 0)
                    + annotation_type_counts.get("ThirdPersonOnly", 0)
                ) > 0,
            },
            thresholds={"missing_severity": fp_cfg["missing_severity"]},
        )
    )

    # 3. Unused nodes
    scene_reachable: set[int] = set()
    for sc in scenes:
        roots = [int(idx) for idx in sc.get("nodes", []) if _is_int(idx)]
        scene_reachable.update(_collect_subtree_nodes(nodes, roots))

    referenced_nodes: set[int] = set()
    for skin in skins:
        for j in skin.get("joints", []):
            if _is_int(j):
                referenced_nodes.add(int(j))
        if _is_int(skin.get("skeleton")):
            referenced_nodes.add(int(skin["skeleton"]))
    for anim in animations:
        for ch in _as_list(anim.get("channels")):
            if isinstance(ch, Mapping):
                target = ch.get("target")
                if isinstance(target, Mapping) and _is_int(target.get("node")):
                    referenced_nodes.add(int(target["node"]))
    for n_idx, node in enumerate(nodes):
        if any(k in node for k in ("mesh", "skin", "camera")):
            referenced_nodes.add(n_idx)
        n_exts = node.get("extensions")
        if isinstance(n_exts, Mapping) and n_exts:
            referenced_nodes.add(n_idx)
            nc = n_exts.get("VRMC_node_constraint")
            if isinstance(nc, Mapping) and isinstance(nc.get("constraint"), Mapping):
                for c_body in nc["constraint"].values():
                    if isinstance(c_body, Mapping) and _is_int(c_body.get("source")):
                        referenced_nodes.add(int(c_body["source"]))
    if isinstance(exts.get("VRMC_vrm"), Mapping):
        vrm1 = exts["VRMC_vrm"]
        hb = _as_dict(_as_dict(vrm1.get("humanoid")).get("humanBones"))
        if isinstance(hb, Mapping):
            for entry in hb.values():
                if isinstance(entry, Mapping) and _is_int(entry.get("node")):
                    referenced_nodes.add(int(entry["node"]))
        fp = _as_dict(vrm1.get("firstPerson"))
        if isinstance(fp, Mapping) and isinstance(fp.get("meshAnnotations"), list):
            for a in fp["meshAnnotations"]:
                if isinstance(a, Mapping) and _is_int(a.get("node")):
                    referenced_nodes.add(int(a["node"]))
        expr = _as_dict(vrm1.get("expressions"))
        if isinstance(expr, Mapping):
            for group_key in ("preset", "custom"):
                g = expr.get(group_key)
                if isinstance(g, Mapping):
                    for edef in g.values():
                        if isinstance(edef, Mapping) and isinstance(edef.get("morphTargetBinds"), list):
                            for b in edef["morphTargetBinds"]:
                                if isinstance(b, Mapping) and _is_int(b.get("node")):
                                    referenced_nodes.add(int(b["node"]))
    if isinstance(exts.get("VRMC_springBone"), Mapping):
        sb = exts["VRMC_springBone"]
        for c in _as_list(sb.get("colliders")):
            if isinstance(c, Mapping) and _is_int(c.get("node")):
                referenced_nodes.add(int(c["node"]))
        for sp in _as_list(sb.get("springs")):
            if isinstance(sp, Mapping):
                if _is_int(sp.get("center")):
                    referenced_nodes.add(int(sp["center"]))
                for j in _as_list(sp.get("joints")):
                    if isinstance(j, Mapping) and _is_int(j.get("node")):
                        referenced_nodes.add(int(j["node"]))
    if isinstance(exts.get("VRM"), Mapping):
        vrm0 = exts["VRM"]
        hb_list = _as_list(_as_dict(vrm0.get("humanoid")).get("humanBones"))
        if isinstance(hb_list, list):
            for entry in hb_list:
                if isinstance(entry, Mapping) and _is_int(entry.get("node")):
                    referenced_nodes.add(int(entry["node"]))
        fp0 = _as_dict(vrm0.get("firstPerson"))
        if isinstance(fp0, Mapping) and _is_int(fp0.get("firstPersonBone")):
            referenced_nodes.add(int(fp0["firstPersonBone"]))
        sec0 = _as_dict(vrm0.get("secondaryAnimation"))
        if isinstance(sec0, Mapping):
            for cg in _as_list(sec0.get("colliderGroups")):
                if isinstance(cg, Mapping) and _is_int(cg.get("node")):
                    referenced_nodes.add(int(cg["node"]))
            for bg in _as_list(sec0.get("boneGroups")):
                if isinstance(bg, Mapping):
                    if _is_int(bg.get("center")):
                        referenced_nodes.add(int(bg["center"]))
                    roots = [int(b) for b in _as_list(bg.get("bones")) if _is_int(b)]
                    referenced_nodes.update(_collect_subtree_nodes(nodes, roots))

    unattached_nodes: list[int] = []
    empty_leaf_nodes: list[int] = []
    has_scenes = len(scenes) > 0
    for n_idx, node in enumerate(nodes):
        has_children = isinstance(node.get("children"), list) and len(node["children"]) > 0
        if has_scenes and n_idx not in scene_reachable and n_idx not in referenced_nodes:
            unattached_nodes.append(n_idx)
        elif not has_children and n_idx not in referenced_nodes:
            empty_leaf_nodes.append(n_idx)

    unused_node_indices = sorted(set(unattached_nodes) | set(empty_leaf_nodes))
    un_cfg = cfg["unused_nodes"]
    status, severity = _evaluate_upper_thresholds(
        len(unused_node_indices),
        warning_max=un_cfg["warning_max"],
        error_max=un_cfg["error_max"],
    )
    checks.append(
        _make_check(
            check_id="other.unused_nodes",
            category="other",
            name="Unused nodes",
            status=status,
            severity=severity,
            message=(
                f"Found {len(unused_node_indices)} unused node(s) out of {len(nodes)} total "
                f"(unattached: {len(unattached_nodes)}, empty unreferenced leaves: {len(empty_leaf_nodes)}; "
                f"warning > {un_cfg['warning_max']}, error > {un_cfg['error_max']})."
            ),
            evidence={
                "total_nodes": len(nodes),
                "unused_node_count": len(unused_node_indices),
                "unattached_node_count": len(unattached_nodes),
                "empty_leaf_node_count": len(empty_leaf_nodes),
                "unused_node_indices": unused_node_indices,
                "unused_node_names": [
                    nodes[i].get("name", f"node[{i}]") for i in unused_node_indices
                ],
            },
            thresholds={
                "warning_max": un_cfg["warning_max"],
                "error_max": un_cfg["error_max"],
            },
        )
    )

    # 4. Unused materials
    used_materials: set[int] = set()
    for mesh in meshes:
        for prim in mesh.get("primitives", []):
            if "material" in prim and _is_int(prim["material"]):
                used_materials.add(int(prim["material"]))

    unused_mat_list = [
        {
            "index": idx,
            "name": mat.get("name") if isinstance(mat.get("name"), str) else f"material[{idx}]",
        }
        for idx, mat in enumerate(materials)
        if idx not in used_materials
    ]
    um_cfg = cfg["unused_materials"]
    status, severity = _evaluate_upper_thresholds(
        len(unused_mat_list),
        warning_max=um_cfg["warning_max"],
        error_max=um_cfg["error_max"],
    )
    checks.append(
        _make_check(
            check_id="other.unused_materials",
            category="other",
            name="Unused materials",
            status=status,
            severity=severity,
            message=(
                f"Found {len(unused_mat_list)} unused material(s) out of {len(materials)} total "
                f"(warning > {um_cfg['warning_max']}, error > {um_cfg['error_max']})."
            ),
            evidence={
                "total_materials": len(materials),
                "used_material_count": len(used_materials),
                "unused_material_count": len(unused_mat_list),
                "unused_materials": unused_mat_list,
            },
            thresholds={
                "warning_max": um_cfg["warning_max"],
                "error_max": um_cfg["error_max"],
            },
        )
    )

    return checks


# ---------------------------------------------------------------------------
# Public API & CLI
# ---------------------------------------------------------------------------


def lint_gltf(
    gltf: Mapping[str, Any],
    *,
    config: Mapping[str, Any] | None = None,
    config_path: str | Path | None = None,
) -> dict[str, Any]:
    """Run all VRM/glTF quality diagnostics on ``gltf`` without mutating it."""
    if config is not None and config_path is not None:
        raise LintConfigError(
            "Specify at most one of 'config' or 'config_path', not both."
        )

    validate_gltf_input(gltf)

    if config is not None:
        resolved_cfg = validate_thresholds(config)
        cfg_source = "<in-memory>"
    else:
        effective_path = Path(config_path) if config_path is not None else DEFAULT_CONFIG_PATH
        resolved_cfg = load_thresholds(effective_path)
        cfg_source = str(effective_path)

    vrm_version = _detect_vrm_version(gltf)
    buffer_cache = _get_buffer_bytes_cache(gltf)

    checks: list[dict[str, Any]] = []
    checks.extend(
        _diagnose_structure(gltf, resolved_cfg["structure"], vrm_version, buffer_cache)
    )
    checks.extend(_diagnose_expressions(gltf, resolved_cfg["expressions"], vrm_version))
    checks.extend(_diagnose_spring_bone(gltf, resolved_cfg["spring_bone"], vrm_version))
    checks.extend(_diagnose_textures(gltf, resolved_cfg["textures"], buffer_cache))
    checks.extend(_diagnose_meta(gltf, resolved_cfg["meta"], vrm_version))
    checks.extend(_diagnose_other(gltf, resolved_cfg["other"], vrm_version))

    ok_count = 0
    error_count = 0
    warning_count = 0
    info_issue_count = 0
    by_category: dict[str, dict[str, int]] = {
        cat: {"total": 0, "ok": 0, "info": 0, "warning": 0, "error": 0}
        for cat in CATEGORY_ORDER
    }

    for chk in checks:
        cat_stats = by_category[chk["category"]]
        cat_stats["total"] += 1
        if chk["status"] == "ok":
            ok_count += 1
            cat_stats["ok"] += 1
        else:
            sev = chk["severity"]
            cat_stats[sev] += 1
            if sev == "error":
                error_count += 1
            elif sev == "warning":
                warning_count += 1
            else:
                info_issue_count += 1

    if error_count > 0:
        overall_status = "error"
    elif warning_count > 0:
        overall_status = "warning"
    elif info_issue_count > 0:
        overall_status = "info"
    else:
        overall_status = "ok"

    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "vrm_version": vrm_version,
        "config_source": cfg_source,
        "config_schema_version": resolved_cfg["schema_version"],
        "summary": {
            "overall_status": overall_status,
            "total_checks": len(checks),
            "ok": ok_count,
            "error": error_count,
            "warning": warning_count,
            "info": info_issue_count,
            "by_category": by_category,
        },
        "checks": checks,
    }


def format_report_json(report: Mapping[str, Any], *, indent: int = 2) -> str:
    """Serialize a lint report dict to pretty-printed UTF-8 JSON."""
    return json.dumps(report, ensure_ascii=False, indent=indent) + "\n"


def _summarize_evidence_line(evidence: Mapping[str, Any]) -> str:
    parts: list[str] = []
    for k, v in evidence.items():
        if isinstance(v, (int, float, bool, str)) or v is None:
            parts.append(f"{k}={v}")
        elif isinstance(v, list):
            if len(v) <= 5 and all(isinstance(x, (str, int, float)) for x in v):
                parts.append(f"{k}={v}")
            else:
                parts.append(f"{k}=[{len(v)} item(s)]")
        elif isinstance(v, dict):
            if len(v) <= 5 and all(isinstance(val, (int, float, bool, str)) for val in v.values()):
                parts.append(f"{k}={v}")
            else:
                parts.append(f"{k}={{{len(v)} key(s)}}")
    return ", ".join(parts)


def format_report_text(report: Mapping[str, Any]) -> str:
    """Format a lint report dict as human-readable text."""
    summary = report["summary"]
    lines: list[str] = [
        "=== VRM Quality Lint Report ===",
        f"VRM Version:    {report['vrm_version']}",
        f"Overall Status: {summary['overall_status'].upper()}",
        (
            f"Summary:        {summary['total_checks']} checks | "
            f"{summary['error']} error, {summary['warning']} warning, "
            f"{summary['info']} info, {summary['ok']} ok"
        ),
        f"Config:         {report['config_source']}",
        "",
    ]

    checks_by_cat: dict[str, list[Mapping[str, Any]]] = {cat: [] for cat in CATEGORY_ORDER}
    for chk in report["checks"]:
        checks_by_cat.setdefault(chk["category"], []).append(chk)

    for cat in CATEGORY_ORDER:
        cat_checks = checks_by_cat.get(cat, [])
        if not cat_checks:
            continue
        lines.append(f"[{cat}]")
        for chk in cat_checks:
            if chk["status"] == "ok":
                tag = " OK  "
            else:
                tag = {
                    "error": "ERROR",
                    "warning": "WARN ",
                    "info": "INFO ",
                }.get(chk["severity"], chk["severity"].upper())
            lines.append(f"  [{tag}] {chk['id']} ({chk['name']}): {chk['message']}")
            ev_line = _summarize_evidence_line(chk["evidence"])
            if ev_line:
                lines.append(f"          evidence: {ev_line}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _same_resolved_path(path_a: Path, path_b: Path) -> bool:
    try:
        return path_a.resolve() == path_b.resolve()
    except OSError:
        return str(path_a) == str(path_b)


def lint_file(
    input_path: str | Path,
    *,
    config_path: str | Path | None = None,
    json_output_path: str | Path | None = None,
    text_output_path: str | Path | None = None,
    indent: int = 2,
) -> tuple[dict[str, Any], str]:
    """Read a glTF JSON file, run diagnostics, and optionally write report files.

    Never mutates or overwrites the input file or config file. If validation or
    parsing fails, raises an error without writing any output files.
    """
    in_path = Path(input_path)
    cfg_path = Path(config_path) if config_path is not None else DEFAULT_CONFIG_PATH

    out_targets: list[Path] = []
    if json_output_path is not None:
        out_targets.append(Path(json_output_path))
    if text_output_path is not None:
        out_targets.append(Path(text_output_path))
    if (
        json_output_path is not None
        and text_output_path is not None
        and _same_resolved_path(Path(json_output_path), Path(text_output_path))
    ):
        raise LintValidationError(
            "json_output_path and text_output_path must not point to the same file."
        )

    for out_p in out_targets:
        if _same_resolved_path(out_p, in_path):
            raise LintValidationError(
                f"Refusing to overwrite input file '{in_path}' with output '{out_p}'."
            )
        if _same_resolved_path(out_p, cfg_path):
            raise LintValidationError(
                f"Refusing to overwrite threshold config '{cfg_path}' with output '{out_p}'."
            )

    try:
        raw_text = in_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise LintValidationError(f"Failed to read input file '{in_path}': {exc}") from exc

    try:
        gltf_data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise LintValidationError(
            f"Failed to parse input JSON '{in_path}': {exc}"
        ) from exc

    report = lint_gltf(gltf_data, config_path=cfg_path)
    text_report = format_report_text(report)

    if json_output_path is not None:
        jp = Path(json_output_path)
        jp.parent.mkdir(parents=True, exist_ok=True)
        jp.write_text(format_report_json(report, indent=indent), encoding="utf-8")

    if text_output_path is not None:
        tp = Path(text_output_path)
        tp.parent.mkdir(parents=True, exist_ok=True)
        tp.write_text(text_report, encoding="utf-8")

    return report, text_report


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vrm_lint",
        description="Read-only VRM/glTF quality diagnostics (lint).",
    )
    parser.add_argument(
        "input",
        help="Path to input glTF/VRM JSON file.",
    )
    parser.add_argument(
        "--config",
        default=None,
        help=f"Path to external threshold JSON config (default: {DEFAULT_CONFIG_PATH}).",
    )
    parser.add_argument(
        "--format",
        choices=("text", "json", "both"),
        default="text",
        help="Output format printed to stdout (default: text).",
    )
    parser.add_argument(
        "--json-out",
        default=None,
        help="Optional output file path for the JSON diagnostic report.",
    )
    parser.add_argument(
        "--text-out",
        default=None,
        help="Optional output file path for the human-readable text report.",
    )
    parser.add_argument(
        "--indent",
        type=int,
        default=2,
        help="JSON indentation spaces (default: 2).",
    )
    parser.add_argument(
        "--fail-on-error",
        action="store_true",
        help="Return exit code 2 if one or more error-severity issues are detected.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point. Returns 0 on success, 1 on invalid input/config, 2 on --fail-on-error."""
    parser = _build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        report, text_report = lint_file(
            input_path=args.input,
            config_path=args.config,
            json_output_path=args.json_out,
            text_output_path=args.text_out,
            indent=args.indent,
        )
    except (LintError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.format == "text":
        sys.stdout.write(text_report)
    elif args.format == "json":
        sys.stdout.write(format_report_json(report, indent=args.indent))
    else:
        sys.stdout.write(text_report)
        sys.stdout.write("\n")
        sys.stdout.write(format_report_json(report, indent=args.indent))

    if args.fail_on_error and report["summary"]["error"] > 0:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
