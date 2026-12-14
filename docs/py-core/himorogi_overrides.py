"""Himorogi user overrides configuration loader, validator, and merger.

Supports rule-dictionary diff JSON files (``schema_version: 1``) so users and
future visual viewers can customize Himorogi rule dictionaries without editing
built-in rule files or source code.

Top-level JSON sections correspond to Himorogi modules. Currently only the
``springbone`` section is applied; recognized future module sections (e.g.
``lint``, ``expressions``, ``mtoon``) are preserved as explicit
``unsupported_sections`` entries in validation and application reports rather
than being silently dropped.

Design guarantees:
- Pure Python standard library only, no network access.
- Non-destructive: never mutates default rule dicts or input override dicts.
- Strict schema validation: unknown top-level keys, unknown categories,
  unknown keys inside ``springbone``, wrong types, non-finite numbers, or
  ``chain_overrides`` pointing at a nonexistent category fail loudly with
  ``OverrideValidationError`` and produce no output files.
- Safety bounds are never bypassed: numeric preset overrides are clamped to
  ``bounds`` and every clamp is recorded in the application report.
- CLI validation mode validates a given overrides JSON file and exits 0 on
  success or 1 on error without creating any files.
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

OVERRIDE_SCHEMA_VERSION = 1
OVERRIDE_SCHEMA_VERSIONS = frozenset({1})

TOP_LEVEL_META_KEYS = frozenset({"schema_version", "description"})
SUPPORTED_SECTIONS = frozenset({"springbone"})
KNOWN_UNSUPPORTED_SECTIONS = frozenset(
    {
        "lint",
        "expressions",
        "expressions_v0",
        "expression_fill",
        "mtoon",
        "annotate",
        "skirt_collider",
        "twist",
        "version",
        "pipeline",
        "rules",
        "apply",
        "verify",
    }
)

SPRINGBONE_SECTION_KEYS = frozenset({"keywords", "chain_overrides", "presets"})
SPRINGBONE_KEYWORD_DIFF_KEYS = frozenset({"add_keywords", "remove_keywords"})
SPRINGBONE_BOUNDED_PARAMS: tuple[str, ...] = (
    "stiffness",
    "gravityPower",
    "dragForce",
    "hitRadius",
)
SPRINGBONE_JOINT_PROFILE_KEYS: tuple[str, ...] = (
    "stiffness_tip_ratio",
    "gravity_tip_ratio",
    "drag_tip_ratio",
    "hit_radius_tip_ratio",
)
SPRINGBONE_PRESET_KEYS = frozenset(
    {
        *SPRINGBONE_BOUNDED_PARAMS,
        "gravityDir",
        "joint_profile",
        "collider_group_regions",
    }
)
CHAIN_OVERRIDE_EXCLUDE = "exclude"

CHAIN_OVERRIDE_STATUS_LABELS_JA: dict[str, str] = {
    "pending": "未評価",
    "applied": "適用（直接指定）",
    "excluded": "除外（ユーザー上書き）",
    "no_match": "一致なし",
    "skipped": "スキップ",
}

DEFAULT_SPRINGBONE_PRESETS_PATH = (
    Path(__file__).resolve().parent / "rules" / "springbone_presets.json"
)

_ROUND_DIGITS = 6
_VECTOR_EPS = 1e-12


class OverrideError(ValueError):
    """Base exception for Himorogi user overrides errors."""


class OverrideLoadError(OverrideError):
    """Raised when an overrides JSON file cannot be read or parsed."""


class OverrideValidationError(OverrideError):
    """Raised when an overrides dict fails schema or reference validation."""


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


def _normalize_vec3(vec: Any, path: str) -> list[float]:
    if not isinstance(vec, list) or len(vec) != 3:
        raise OverrideValidationError(
            f"Override field '{path}' must be a 3-element numeric array."
        )
    vals: list[float] = []
    for idx, item in enumerate(vec):
        if not _is_number(item):
            raise OverrideValidationError(
                f"Override field '{path}[{idx}]' must be a finite number, got {item!r}."
            )
        vals.append(float(item))
    norm = math.sqrt(vals[0] * vals[0] + vals[1] * vals[1] + vals[2] * vals[2])
    if norm <= _VECTOR_EPS:
        raise OverrideValidationError(
            f"Override field '{path}' must be a non-zero 3D vector."
        )
    return [
        _round_float(vals[0] / norm),
        _round_float(vals[1] / norm),
        _round_float(vals[2] / norm),
    ]


def _require_string_list(obj: Any, path: str) -> list[str]:
    if not isinstance(obj, list):
        raise OverrideValidationError(
            f"Override field '{path}' must be a list of non-empty strings, "
            f"got {type(obj).__name__}."
        )
    out: list[str] = []
    for idx, item in enumerate(obj):
        if not isinstance(item, str) or not item.strip():
            raise OverrideValidationError(
                f"Override field '{path}[{idx}]' must be a non-empty string, "
                f"got {item!r}."
            )
        out.append(item)
    return out


def _load_default_springbone_presets(
    presets_path: str | Path | None = None,
) -> dict[str, Any]:
    path = (
        Path(presets_path)
        if presets_path is not None
        else DEFAULT_SPRINGBONE_PRESETS_PATH
    )
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise OverrideLoadError(
            f"Failed to read default SpringBone presets file '{path}': {exc}"
        ) from exc
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise OverrideLoadError(
            f"Invalid JSON in default SpringBone presets file '{path}': {exc}"
        ) from exc
    if not isinstance(parsed, dict):
        raise OverrideValidationError(
            f"Default SpringBone presets file '{path}' must contain a JSON object."
        )
    return parsed


def _extract_springbone_schema_context(
    default_presets: Mapping[str, Any],
) -> tuple[list[str], dict[str, tuple[float, float]]]:
    if not isinstance(default_presets, Mapping):
        raise OverrideValidationError(
            "Default SpringBone presets must be a JSON object (mapping)."
        )

    detection = default_presets.get("detection")
    if not isinstance(detection, Mapping):
        raise OverrideValidationError(
            "Default SpringBone presets missing 'detection' object."
        )
    cat_order = detection.get("category_order")
    if not isinstance(cat_order, list) or not cat_order or not all(
        isinstance(c, str) and c.strip() for c in cat_order
    ):
        raise OverrideValidationError(
            "Default SpringBone presets missing valid 'detection.category_order'."
        )
    cat_rules = detection.get("category_rules")
    if not isinstance(cat_rules, Mapping):
        raise OverrideValidationError(
            "Default SpringBone presets missing 'detection.category_rules'."
        )
    presets_map = default_presets.get("presets")
    if not isinstance(presets_map, Mapping):
        raise OverrideValidationError(
            "Default SpringBone presets missing 'presets' object."
        )
    for cat in cat_order:
        if cat not in cat_rules or cat not in presets_map:
            raise OverrideValidationError(
                f"Default SpringBone presets missing rule/preset definition for category {cat!r}."
            )

    raw_bounds = default_presets.get("bounds")
    if not isinstance(raw_bounds, Mapping):
        raise OverrideValidationError(
            "Default SpringBone presets missing 'bounds' object."
        )
    bounds: dict[str, tuple[float, float]] = {}
    for key in SPRINGBONE_BOUNDED_PARAMS:
        pair = raw_bounds.get(key)
        if (
            not isinstance(pair, Sequence)
            or isinstance(pair, (str, bytes))
            or len(pair) != 2
            or not _is_number(pair[0])
            or not _is_number(pair[1])
        ):
            raise OverrideValidationError(
                f"Default SpringBone presets has invalid 'bounds.{key}': {pair!r}."
            )
        lo, hi = float(pair[0]), float(pair[1])
        if lo > hi:
            raise OverrideValidationError(
                f"Default SpringBone presets has inverted 'bounds.{key}': [{lo}, {hi}]."
            )
        bounds[key] = (lo, hi)

    return list(cat_order), bounds


def load_overrides(path: str | Path) -> dict[str, Any]:
    """Read and parse a user overrides JSON file without mutating disk."""
    p = Path(path)
    try:
        raw_text = p.read_text(encoding="utf-8")
    except OSError as exc:
        raise OverrideLoadError(
            f"Failed to read overrides file '{p}': {exc}"
        ) from exc
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise OverrideLoadError(
            f"Invalid JSON in overrides file '{p}': {exc}"
        ) from exc
    if not isinstance(parsed, dict):
        raise OverrideValidationError(
            f"Overrides file '{p}' root must be a JSON object, "
            f"got {type(parsed).__name__}."
        )
    return parsed


def resolve_overrides_input(
    overrides: Mapping[str, Any] | str | Path,
) -> tuple[dict[str, Any], str]:
    """Resolve an overrides argument (dict or file path) to ``(dict_copy, source)``.

    Does not mutate ``overrides`` when a mapping is supplied.
    """
    if isinstance(overrides, (str, Path)):
        p = Path(overrides)
        return load_overrides(p), str(p)
    if isinstance(overrides, Mapping):
        return copy.deepcopy(dict(overrides)), "<in-memory>"
    raise OverrideValidationError(
        "Overrides must be a JSON object (dict) or file path (str/Path), "
        f"got {type(overrides).__name__}."
    )


def _clamp_with_meta(
    value: float, lo: float, hi: float
) -> tuple[float, bool, str | None]:
    if value < lo:
        return lo, True, "min"
    if value > hi:
        return hi, True, "max"
    return value, False, None


def _validate_springbone_section(
    raw_sb: Any,
    valid_categories: Sequence[str],
    bounds: Mapping[str, tuple[float, float]],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if not isinstance(raw_sb, Mapping):
        raise OverrideValidationError(
            f"Section 'springbone' must be a JSON object, got {type(raw_sb).__name__}."
        )

    valid_cat_set = set(valid_categories)
    valid_cat_sorted = sorted(valid_cat_set)

    unknown_sb_keys = sorted(
        k for k in raw_sb.keys() if not isinstance(k, str) or k not in SPRINGBONE_SECTION_KEYS
    )
    if unknown_sb_keys:
        raise OverrideValidationError(
            f"Unknown key(s) in 'springbone' section: {unknown_sb_keys}. "
            f"Allowed keys: {sorted(SPRINGBONE_SECTION_KEYS)}."
        )

    normalized_keywords: dict[str, dict[str, list[str]]] = {}
    if "keywords" in raw_sb:
        raw_kw_map = raw_sb["keywords"]
        if not isinstance(raw_kw_map, Mapping):
            raise OverrideValidationError(
                "Override field 'springbone.keywords' must be a JSON object "
                f"mapping category names to keyword diffs, got {type(raw_kw_map).__name__}."
            )
        for cat, diff in raw_kw_map.items():
            if not isinstance(cat, str) or cat not in valid_cat_set:
                raise OverrideValidationError(
                    f"Unknown category {cat!r} in 'springbone.keywords'. "
                    f"Valid categories: {valid_cat_sorted}."
                )
            if not isinstance(diff, Mapping):
                raise OverrideValidationError(
                    f"Override field 'springbone.keywords.{cat}' must be a JSON object, "
                    f"got {type(diff).__name__}."
                )
            unknown_diff_keys = sorted(
                k
                for k in diff.keys()
                if not isinstance(k, str) or k not in SPRINGBONE_KEYWORD_DIFF_KEYS
            )
            if unknown_diff_keys:
                raise OverrideValidationError(
                    f"Unknown key(s) in 'springbone.keywords.{cat}': {unknown_diff_keys}. "
                    f"Allowed keys: {sorted(SPRINGBONE_KEYWORD_DIFF_KEYS)}."
                )
            entry: dict[str, list[str]] = {}
            if "add_keywords" in diff:
                entry["add_keywords"] = _require_string_list(
                    diff["add_keywords"],
                    f"springbone.keywords.{cat}.add_keywords",
                )
            if "remove_keywords" in diff:
                entry["remove_keywords"] = _require_string_list(
                    diff["remove_keywords"],
                    f"springbone.keywords.{cat}.remove_keywords",
                )
            normalized_keywords[cat] = entry

    normalized_chain_overrides: dict[str, str] = {}
    if "chain_overrides" in raw_sb:
        raw_co = raw_sb["chain_overrides"]
        if not isinstance(raw_co, Mapping):
            raise OverrideValidationError(
                "Override field 'springbone.chain_overrides' must be a JSON object "
                f"mapping root bone names to a category or '{CHAIN_OVERRIDE_EXCLUDE}', "
                f"got {type(raw_co).__name__}."
            )
        for bone_name, target in raw_co.items():
            if not isinstance(bone_name, str) or not bone_name.strip():
                raise OverrideValidationError(
                    f"Key in 'springbone.chain_overrides' must be a non-empty bone name string, "
                    f"got {bone_name!r}."
                )
            if not isinstance(target, str) or not target.strip():
                raise OverrideValidationError(
                    f"Override field 'springbone.chain_overrides.{bone_name}' must be a "
                    f"category name or '{CHAIN_OVERRIDE_EXCLUDE}', got {target!r}."
                )
            if target != CHAIN_OVERRIDE_EXCLUDE and target not in valid_cat_set:
                raise OverrideValidationError(
                    f"Invalid target {target!r} for 'springbone.chain_overrides.{bone_name}': "
                    f"must be '{CHAIN_OVERRIDE_EXCLUDE}' or a valid category ({valid_cat_sorted})."
                )
            clean_bone = bone_name.strip()
            if clean_bone in normalized_chain_overrides:
                raise OverrideValidationError(
                    f"Duplicate bone name {clean_bone!r} in 'springbone.chain_overrides' "
                    "after trimming whitespace."
                )
            normalized_chain_overrides[clean_bone] = target

    normalized_presets: dict[str, dict[str, Any]] = {}
    clamped_preview: list[dict[str, Any]] = []
    if "presets" in raw_sb:
        raw_presets = raw_sb["presets"]
        if not isinstance(raw_presets, Mapping):
            raise OverrideValidationError(
                "Override field 'springbone.presets' must be a JSON object "
                f"mapping category names to partial preset overrides, got {type(raw_presets).__name__}."
            )
        for cat, p_raw in raw_presets.items():
            if not isinstance(cat, str) or cat not in valid_cat_set:
                raise OverrideValidationError(
                    f"Unknown category {cat!r} in 'springbone.presets'. "
                    f"Valid categories: {valid_cat_sorted}."
                )
            if not isinstance(p_raw, Mapping):
                raise OverrideValidationError(
                    f"Override field 'springbone.presets.{cat}' must be a JSON object, "
                    f"got {type(p_raw).__name__}."
                )
            unknown_p_keys = sorted(
                k
                for k in p_raw.keys()
                if not isinstance(k, str) or k not in SPRINGBONE_PRESET_KEYS
            )
            if unknown_p_keys:
                raise OverrideValidationError(
                    f"Unknown key(s) in 'springbone.presets.{cat}': {unknown_p_keys}. "
                    f"Allowed keys: {sorted(SPRINGBONE_PRESET_KEYS)}."
                )

            norm_p: dict[str, Any] = {}
            for pkey in SPRINGBONE_BOUNDED_PARAMS:
                if pkey not in p_raw:
                    continue
                pval = p_raw[pkey]
                if not _is_number(pval):
                    raise OverrideValidationError(
                        f"Override field 'springbone.presets.{cat}.{pkey}' must be a "
                        f"finite number, got {pval!r}."
                    )
                req_f = float(pval)
                lo, hi = bounds[pkey]
                clamped_f, was_clamped, direction = _clamp_with_meta(req_f, lo, hi)
                norm_p[pkey] = req_f
                if was_clamped:
                    clamped_preview.append(
                        {
                            "category": cat,
                            "parameter": pkey,
                            "requested": _round_float(req_f),
                            "clamped_to": _round_float(clamped_f),
                            "bounds": [lo, hi],
                            "clamp_direction": direction,
                        }
                    )

            if "gravityDir" in p_raw:
                norm_p["gravityDir"] = _normalize_vec3(
                    p_raw["gravityDir"], f"springbone.presets.{cat}.gravityDir"
                )

            if "joint_profile" in p_raw:
                raw_jp = p_raw["joint_profile"]
                if not isinstance(raw_jp, Mapping):
                    raise OverrideValidationError(
                        f"Override field 'springbone.presets.{cat}.joint_profile' must be "
                        f"a JSON object, got {type(raw_jp).__name__}."
                    )
                unknown_jp_keys = sorted(
                    k
                    for k in raw_jp.keys()
                    if not isinstance(k, str) or k not in SPRINGBONE_JOINT_PROFILE_KEYS
                )
                if unknown_jp_keys:
                    raise OverrideValidationError(
                        f"Unknown key(s) in 'springbone.presets.{cat}.joint_profile': "
                        f"{unknown_jp_keys}. Allowed keys: {list(SPRINGBONE_JOINT_PROFILE_KEYS)}."
                    )
                norm_jp: dict[str, float] = {}
                for rkey in SPRINGBONE_JOINT_PROFILE_KEYS:
                    if rkey not in raw_jp:
                        continue
                    rval = raw_jp[rkey]
                    if not _is_number(rval) or float(rval) < 0.0:
                        raise OverrideValidationError(
                            f"Override field 'springbone.presets.{cat}.joint_profile.{rkey}' "
                            f"must be a finite number >= 0, got {rval!r}."
                        )
                    norm_jp[rkey] = float(rval)
                norm_p["joint_profile"] = norm_jp

            if "collider_group_regions" in p_raw:
                norm_p["collider_group_regions"] = _require_string_list(
                    p_raw["collider_group_regions"],
                    f"springbone.presets.{cat}.collider_group_regions",
                )

            normalized_presets[cat] = norm_p

    normalized_sb: dict[str, Any] = {}
    if "keywords" in raw_sb:
        normalized_sb["keywords"] = normalized_keywords
    if "chain_overrides" in raw_sb:
        normalized_sb["chain_overrides"] = normalized_chain_overrides
    if "presets" in raw_sb:
        normalized_sb["presets"] = normalized_presets

    return normalized_sb, clamped_preview


def validate_overrides(
    overrides: Mapping[str, Any],
    *,
    default_springbone_presets: Mapping[str, Any] | None = None,
    springbone_presets_path: str | Path | None = None,
) -> dict[str, Any]:
    """Validate an overrides JSON mapping against schema_version 1 and rule defaults.

    Non-destructive: does not mutate ``overrides`` or ``default_springbone_presets``.
    Raises ``OverrideValidationError`` on any schema or reference error.
    """
    if default_springbone_presets is not None and springbone_presets_path is not None:
        raise OverrideValidationError(
            "Specify either 'default_springbone_presets' or 'springbone_presets_path', not both."
        )
    if not isinstance(overrides, Mapping):
        raise OverrideValidationError(
            f"Overrides must be a JSON object (dict), got {type(overrides).__name__}."
        )

    if "schema_version" not in overrides:
        raise OverrideValidationError(
            "Overrides missing required field 'schema_version'."
        )
    sv = overrides["schema_version"]
    if not _is_int(sv) or int(sv) not in OVERRIDE_SCHEMA_VERSIONS:
        raise OverrideValidationError(
            f"Unsupported or invalid 'schema_version': {sv!r} "
            f"(supported: {sorted(OVERRIDE_SCHEMA_VERSIONS)})."
        )

    if "description" in overrides and not isinstance(overrides["description"], str):
        raise OverrideValidationError(
            "Override field 'description' must be a string, "
            f"got {type(overrides['description']).__name__}."
        )

    all_known_top_keys = (
        TOP_LEVEL_META_KEYS | SUPPORTED_SECTIONS | KNOWN_UNSUPPORTED_SECTIONS
    )
    unknown_top = sorted(
        k for k in overrides.keys() if not isinstance(k, str) or k not in all_known_top_keys
    )
    if unknown_top:
        raise OverrideValidationError(
            f"Unknown top-level key(s) in overrides: {unknown_top}. "
            f"Supported sections: {sorted(SUPPORTED_SECTIONS)}; "
            f"recognized future sections: {sorted(KNOWN_UNSUPPORTED_SECTIONS)}; "
            f"metadata keys: {sorted(TOP_LEVEL_META_KEYS)}."
        )

    unsupported_sections: list[dict[str, Any]] = []
    warnings: list[str] = []
    for sec in sorted(KNOWN_UNSUPPORTED_SECTIONS):
        if sec not in overrides:
            continue
        sec_val = overrides[sec]
        if not isinstance(sec_val, Mapping):
            raise OverrideValidationError(
                f"Section '{sec}' must be a JSON object, got {type(sec_val).__name__}."
            )
        reason = (
            f"Section '{sec}' is not yet supported in this version "
            f"(supported: {sorted(SUPPORTED_SECTIONS)}); not applied."
        )
        unsupported_sections.append(
            {
                "section": sec,
                "keys": sorted(str(k) for k in sec_val.keys()),
                "reason": reason,
            }
        )
        warnings.append(reason)

    normalized: dict[str, Any] = {"schema_version": int(sv)}
    if "description" in overrides:
        normalized["description"] = overrides["description"]

    supported_present: list[str] = []
    clamped_preview: list[dict[str, Any]] = []
    if "springbone" in overrides:
        sb_defaults = (
            default_springbone_presets
            if default_springbone_presets is not None
            else _load_default_springbone_presets(springbone_presets_path)
        )
        valid_categories, bounds = _extract_springbone_schema_context(sb_defaults)
        norm_sb, clamped_preview = _validate_springbone_section(
            overrides["springbone"], valid_categories, bounds
        )
        normalized["springbone"] = norm_sb
        supported_present.append("springbone")
        for item in clamped_preview:
            warnings.append(
                f"Preset override 'springbone.presets.{item['category']}.{item['parameter']}'="
                f"{item['requested']} exceeds bounds {item['bounds']} and will be clamped to "
                f"{item['clamped_to']}."
            )

    return {
        "valid": True,
        "schema_version": int(sv),
        "supported_sections": supported_present,
        "unsupported_sections": unsupported_sections,
        "clamped_preview": clamped_preview,
        "warnings": warnings,
        "normalized_overrides": normalized,
    }


def apply_springbone_overrides(
    default_presets: Mapping[str, Any],
    overrides: Mapping[str, Any] | str | Path,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Non-destructively merge user overrides into a SpringBone presets dict.

    Does NOT mutate ``default_presets`` or ``overrides``.
    Returns ``(merged_presets_dict, application_record)``.
    """
    raw_overrides, source = resolve_overrides_input(overrides)
    validation = validate_overrides(
        raw_overrides, default_springbone_presets=default_presets
    )

    merged: dict[str, Any] = copy.deepcopy(dict(default_presets))
    _, bounds = _extract_springbone_schema_context(merged)

    norm_sb = validation["normalized_overrides"].get("springbone", {})

    keywords_record: dict[str, dict[str, list[str]]] = {}
    total_kw_added = 0
    total_kw_removed = 0

    for cat, diff in norm_sb.get("keywords", {}).items():
        rule = merged["detection"]["category_rules"][cat]
        orig_kws: list[str] = list(rule.get("name_keywords", []))

        remove_req = diff.get("remove_keywords", [])
        remove_lower = {kw.strip().lower() for kw in remove_req}

        kept_kws: list[str] = []
        removed_kws: list[str] = []
        removed_lower_hit: set[str] = set()
        for kw in orig_kws:
            klow = kw.strip().lower()
            if klow in remove_lower:
                removed_kws.append(kw)
                removed_lower_hit.add(klow)
            else:
                kept_kws.append(kw)

        not_found_remove: list[str] = []
        seen_nf: set[str] = set()
        for kw in remove_req:
            klow = kw.strip().lower()
            if klow not in removed_lower_hit and klow not in seen_nf:
                not_found_remove.append(kw)
                seen_nf.add(klow)

        existing_lower = {kw.strip().lower() for kw in kept_kws}
        added_kws: list[str] = []
        skipped_dup_add: list[str] = []
        for kw in diff.get("add_keywords", []):
            klow = kw.strip().lower()
            if klow in existing_lower:
                skipped_dup_add.append(kw)
            else:
                kept_kws.append(kw)
                existing_lower.add(klow)
                added_kws.append(kw)

        rule["name_keywords"] = kept_kws
        keywords_record[cat] = {
            "added": added_kws,
            "skipped_duplicate_add": skipped_dup_add,
            "removed": removed_kws,
            "not_found_remove": not_found_remove,
        }
        total_kw_added += len(added_kws)
        total_kw_removed += len(removed_kws)

    presets_record: dict[str, dict[str, Any]] = {}
    clamped_parameters: list[dict[str, Any]] = []
    preset_override_count = 0

    for cat, p_overrides in norm_sb.get("presets", {}).items():
        target_preset = merged["presets"][cat]
        cat_rec: dict[str, Any] = {}

        for pkey in SPRINGBONE_BOUNDED_PARAMS:
            if pkey not in p_overrides:
                continue
            before_val = _round_float(float(target_preset[pkey]))
            req_val = float(p_overrides[pkey])
            lo, hi = bounds[pkey]
            after_raw, was_clamped, direction = _clamp_with_meta(req_val, lo, hi)
            after_val = _round_float(after_raw)
            target_preset[pkey] = after_val

            entry: dict[str, Any] = {
                "before": before_val,
                "requested": _round_float(req_val),
                "after": after_val,
                "changed": after_val != before_val,
                "clamped": was_clamped,
            }
            if was_clamped:
                entry["bounds"] = [lo, hi]
                entry["clamp_direction"] = direction
                clamped_parameters.append(
                    {
                        "category": cat,
                        "parameter": pkey,
                        "before": before_val,
                        "requested": _round_float(req_val),
                        "after": after_val,
                        "bounds": [lo, hi],
                        "clamp_direction": direction,
                    }
                )
            cat_rec[pkey] = entry
            preset_override_count += 1

        if "gravityDir" in p_overrides:
            before_dir = [float(v) for v in target_preset["gravityDir"]]
            after_dir = list(p_overrides["gravityDir"])
            target_preset["gravityDir"] = after_dir
            cat_rec["gravityDir"] = {
                "before": before_dir,
                "requested": after_dir,
                "after": after_dir,
                "changed": after_dir != before_dir,
                "clamped": False,
            }
            preset_override_count += 1

        if "joint_profile" in p_overrides:
            jp_rec: dict[str, Any] = {}
            target_jp = target_preset["joint_profile"]
            for rkey, rval in p_overrides["joint_profile"].items():
                before_r = _round_float(float(target_jp[rkey]))
                after_r = _round_float(float(rval))
                target_jp[rkey] = after_r
                jp_rec[rkey] = {
                    "before": before_r,
                    "requested": after_r,
                    "after": after_r,
                    "changed": after_r != before_r,
                    "clamped": False,
                }
                preset_override_count += 1
            cat_rec["joint_profile"] = jp_rec

        if "collider_group_regions" in p_overrides:
            before_regs = list(target_preset.get("collider_group_regions", []))
            after_regs = list(p_overrides["collider_group_regions"])
            target_preset["collider_group_regions"] = after_regs
            cat_rec["collider_group_regions"] = {
                "before": before_regs,
                "requested": after_regs,
                "after": after_regs,
                "changed": after_regs != before_regs,
                "clamped": False,
            }
            preset_override_count += 1

        if cat_rec:
            presets_record[cat] = cat_rec

    chain_overrides_map: dict[str, str] = dict(norm_sb.get("chain_overrides", {}))
    chain_override_entries: list[dict[str, Any]] = [
        {
            "bone_name": bone_name,
            "target": target,
            "status": "pending",
            "status_label_ja": CHAIN_OVERRIDE_STATUS_LABELS_JA["pending"],
            "matched": False,
            "bone_exists_in_model": False,
            "previous_category": None,
            "applied_category": None,
            "nodes": [],
            "spring_name": None,
            "reason": "Pending model chain evaluation.",
        }
        for bone_name, target in chain_overrides_map.items()
    ]

    unsupported_sections = copy.deepcopy(validation["unsupported_sections"])

    application_record: dict[str, Any] = {
        "schema_version": validation["schema_version"],
        "source": source,
        "supported_sections_present": list(validation["supported_sections"]),
        "unsupported_sections": unsupported_sections,
        "springbone": {
            "keywords": keywords_record,
            "presets": presets_record,
            "clamped_parameters": clamped_parameters,
            "chain_overrides": chain_override_entries,
        },
        "summary": {
            "keywords_added_count": total_kw_added,
            "keywords_removed_count": total_kw_removed,
            "preset_overrides_count": preset_override_count,
            "clamped_count": len(clamped_parameters),
            "chain_overrides_total": len(chain_override_entries),
            "chain_overrides_applied": 0,
            "chain_overrides_excluded": 0,
            "chain_overrides_no_match": 0,
            "chain_overrides_skipped": 0,
            "unsupported_sections_count": len(unsupported_sections),
        },
    }

    return merged, application_record


def merge_overrides(
    default_rules: Mapping[str, Any],
    overrides: Mapping[str, Any] | str | Path,
    *,
    section: str = "springbone",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Generic entry point to non-destructively merge overrides for a module section."""
    if section == "springbone":
        return apply_springbone_overrides(default_rules, overrides)
    raise OverrideValidationError(
        f"Unsupported merge target section {section!r}. "
        f"Supported sections: {sorted(SUPPORTED_SECTIONS)}."
    )


def validate_overrides_file(
    path: str | Path,
    *,
    springbone_presets_path: str | Path | None = None,
) -> dict[str, Any]:
    """Load and validate an overrides JSON file without writing any files."""
    p = Path(path)
    raw = load_overrides(p)
    result = validate_overrides(
        raw, springbone_presets_path=springbone_presets_path
    )
    result["source"] = str(p)
    return result


def format_validation_report_text(
    validation: Mapping[str, Any],
    source: str | None = None,
) -> str:
    """Format a human-readable summary for CLI validation mode."""
    src = source or validation.get("source") or "<in-memory>"
    lines: list[str] = [
        "=== Himorogi Overrides Validation Report ===",
        f"Source             : {src}",
        f"Status             : {'VALID' if validation.get('valid') else 'INVALID'}",
        f"Schema version     : {validation.get('schema_version')}",
        f"Supported sections : {validation.get('supported_sections', [])}",
    ]
    unsupported = validation.get("unsupported_sections", [])
    if unsupported:
        lines.append(
            f"Unsupported sections ({len(unsupported)}): "
            f"{[u['section'] for u in unsupported]}"
        )
        for item in unsupported:
            lines.append(
                f"  - {item['section']} (keys={item.get('keys', [])}): {item['reason']}"
            )
    else:
        lines.append("Unsupported sections: []")

    clamped = validation.get("clamped_preview", [])
    if clamped:
        lines.append(f"Bounds clamping preview ({len(clamped)}):")
        for item in clamped:
            lines.append(
                f"  - {item['category']}.{item['parameter']}: "
                f"requested={item['requested']} -> clamped_to={item['clamped_to']} "
                f"(bounds={item['bounds']})"
            )

    warnings = validation.get("warnings", [])
    if warnings:
        lines.append("Warnings:")
        for w in warnings:
            lines.append(f"  ! {w}")

    return "\n".join(lines) + "\n"


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="himorogi_overrides.py",
        description=(
            "Validate a Himorogi user overrides JSON file (schema_version 1) "
            "against default rule dictionaries without creating any output files."
        ),
    )
    parser.add_argument(
        "overrides",
        help="Path to the user overrides JSON file to validate.",
    )
    parser.add_argument(
        "--presets",
        "--springbone-presets",
        dest="presets",
        default=None,
        help=(
            "Optional path to a SpringBone presets JSON file used for category "
            f"and bounds validation (default: {DEFAULT_SPRINGBONE_PRESETS_PATH})."
        ),
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit validation result as JSON to stdout.",
    )
    parser.add_argument(
        "--indent",
        type=int,
        default=2,
        help="JSON output indentation spaces when --json is set (default: 2).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI validation mode entry point. Returns 0 if valid, 1 on error."""
    parser = _build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        result = validate_overrides_file(
            args.overrides,
            springbone_presets_path=args.presets,
        )
    except (OverrideError, OSError) as exc:
        if args.as_json:
            err_payload = {
                "valid": False,
                "source": str(Path(args.overrides)),
                "error": str(exc),
            }
            sys.stdout.write(
                json.dumps(err_payload, indent=args.indent, ensure_ascii=False) + "\n"
            )
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.as_json:
        output_payload = {
            "valid": result["valid"],
            "source": result["source"],
            "schema_version": result["schema_version"],
            "supported_sections": result["supported_sections"],
            "unsupported_sections": result["unsupported_sections"],
            "clamped_preview": result["clamped_preview"],
            "warnings": result["warnings"],
        }
        sys.stdout.write(
            json.dumps(output_payload, indent=args.indent, ensure_ascii=False) + "\n"
        )
    else:
        sys.stdout.write(format_validation_report_text(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
