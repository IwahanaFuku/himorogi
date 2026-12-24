"""Apply vrm-convert conversion rules to glTF JSON materials (dry-run).

Consumes the phase 1 rule engine (``convert_rules.py``) without modifying its
public API. Given a glTF JSON dictionary and a validated ``RuleSet``, this
module returns a new converted glTF dictionary (leaving the input dictionary
untouched) together with a structured JSON-serializable diff report.

CLI mode performs a dry-run conversion: it writes the converted glTF JSON and
the diff report JSON to separate output files, never overwrites the input file,
and aborts with a clear error message and non-zero exit code without creating
any output files when given invalid input.

Uses the Python standard library only and performs no network access.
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

from convert_rules import (
    RuleLoadError,
    RuleSet,
    TransformedItem,
    convert_material,
    from_gltf_material,
    load_rules,
    resolve_rules_path,
)

REPORT_SCHEMA_VERSION = 1

# Mapping from convert_rules target property names to glTF 2.0 material paths.
# Target properties not listed here are placed under
# ``material["extensions"][ext_name][target_name]``.
_GLTF_PBR_TARGETS = frozenset(
    {
        "baseColorFactor",
        "baseColorTexture",
        "metallicFactor",
        "roughnessFactor",
        "metallicRoughnessTexture",
    }
)
_GLTF_TOP_LEVEL_TARGETS = frozenset(
    {
        "alphaCutoff",
        "alphaMode",
        "doubleSided",
        "normalTexture",
        "occlusionTexture",
        "emissiveTexture",
        "emissiveFactor",
    }
)

# Source property keys that convert_rules.from_gltf_material synthesizes from
# standard glTF fields when they are not already present in extras.properties.
_SYNTHESIZED_SOURCE_PATHS: dict[str, str] = {
    "_Color": "pbrMetallicRoughness.baseColorFactor",
    "_MainTex": "pbrMetallicRoughness.baseColorTexture",
    "_Cutoff": "alphaCutoff",
    "_BumpMap": "normalTexture",
    "_BumpScale": "normalTexture.scale",
    "_EmissionMap": "emissiveTexture",
    "_EmissionColor": "emissiveFactor",
}


class InputValidationError(ValueError):
    """Raised when glTF input data or CLI file paths fail validation."""


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _values_equal(a: Any, b: Any) -> bool:
    """Compare JSON-compatible values while distinguishing bool from int/float."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a is b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_values_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_values_equal(a[k], b[k]) for k in a)
    return type(a) is type(b) and a == b


def validate_gltf(gltf: Any) -> None:
    """Validate that ``gltf`` has the required glTF JSON structure and types.

    Raises ``InputValidationError`` with a descriptive reason on missing
    ``materials`` or unexpected types.
    """
    if not isinstance(gltf, dict):
        raise InputValidationError(
            f"glTF root must be a JSON object (dict), got {type(gltf).__name__}."
        )

    if "materials" not in gltf:
        raise InputValidationError(
            "Invalid glTF input: required top-level key 'materials' is missing."
        )

    materials = gltf["materials"]
    if not isinstance(materials, list):
        raise InputValidationError(
            "Invalid glTF input: 'materials' must be a list, "
            f"got {type(materials).__name__}."
        )

    for ext_list_key in ("extensionsUsed", "extensionsRequired"):
        if ext_list_key in gltf and gltf[ext_list_key] is not None:
            ext_list = gltf[ext_list_key]
            if not isinstance(ext_list, list) or not all(
                isinstance(item, str) for item in ext_list
            ):
                raise InputValidationError(
                    f"Invalid glTF input: '{ext_list_key}' must be a list of strings."
                )

    for idx, mat in enumerate(materials):
        prefix = f"materials[{idx}]"
        if not isinstance(mat, dict):
            raise InputValidationError(
                f"Invalid glTF input: {prefix} must be an object (dict), "
                f"got {type(mat).__name__}."
            )

        if "name" in mat and mat["name"] is not None:
            if not isinstance(mat["name"], str):
                raise InputValidationError(
                    f"Invalid glTF input: {prefix}.name must be a string, "
                    f"got {type(mat['name']).__name__}."
                )

        if "alphaCutoff" in mat and mat["alphaCutoff"] is not None:
            if not _is_finite_number(mat["alphaCutoff"]):
                raise InputValidationError(
                    f"Invalid glTF input: {prefix}.alphaCutoff must be a finite number, "
                    f"got {type(mat['alphaCutoff']).__name__}."
                )

        if "pbrMetallicRoughness" in mat and mat["pbrMetallicRoughness"] is not None:
            pbr = mat["pbrMetallicRoughness"]
            if not isinstance(pbr, dict):
                raise InputValidationError(
                    f"Invalid glTF input: {prefix}.pbrMetallicRoughness must be an object, "
                    f"got {type(pbr).__name__}."
                )
            if "baseColorFactor" in pbr and pbr["baseColorFactor"] is not None:
                bcf = pbr["baseColorFactor"]
                if (
                    not isinstance(bcf, list)
                    or len(bcf) not in (3, 4)
                    or not all(_is_finite_number(c) for c in bcf)
                ):
                    raise InputValidationError(
                        f"Invalid glTF input: {prefix}.pbrMetallicRoughness.baseColorFactor "
                        "must be a list of 3 or 4 finite numbers."
                    )
            if "baseColorTexture" in pbr and pbr["baseColorTexture"] is not None:
                if not isinstance(pbr["baseColorTexture"], dict):
                    raise InputValidationError(
                        f"Invalid glTF input: {prefix}.pbrMetallicRoughness.baseColorTexture "
                        f"must be an object, got {type(pbr['baseColorTexture']).__name__}."
                    )

        if "normalTexture" in mat and mat["normalTexture"] is not None:
            normal_tex = mat["normalTexture"]
            if not isinstance(normal_tex, dict):
                raise InputValidationError(
                    f"Invalid glTF input: {prefix}.normalTexture must be an object, "
                    f"got {type(normal_tex).__name__}."
                )
            if "scale" in normal_tex and normal_tex["scale"] is not None:
                if not _is_finite_number(normal_tex["scale"]):
                    raise InputValidationError(
                        f"Invalid glTF input: {prefix}.normalTexture.scale "
                        f"must be a finite number, got {type(normal_tex['scale']).__name__}."
                    )

        if "emissiveTexture" in mat and mat["emissiveTexture"] is not None:
            if not isinstance(mat["emissiveTexture"], dict):
                raise InputValidationError(
                    f"Invalid glTF input: {prefix}.emissiveTexture must be an object, "
                    f"got {type(mat['emissiveTexture']).__name__}."
                )

        if "emissiveFactor" in mat and mat["emissiveFactor"] is not None:
            ef = mat["emissiveFactor"]
            if (
                not isinstance(ef, list)
                or len(ef) not in (3, 4)
                or not all(_is_finite_number(c) for c in ef)
            ):
                raise InputValidationError(
                    f"Invalid glTF input: {prefix}.emissiveFactor "
                    "must be a list of 3 or 4 finite numbers."
                )

        if "extensions" in mat and mat["extensions"] is not None:
            if not isinstance(mat["extensions"], dict):
                raise InputValidationError(
                    f"Invalid glTF input: {prefix}.extensions must be an object, "
                    f"got {type(mat['extensions']).__name__}."
                )

        if "extras" in mat and mat["extras"] is not None:
            extras = mat["extras"]
            if not isinstance(extras, dict):
                raise InputValidationError(
                    f"Invalid glTF input: {prefix}.extras must be an object, "
                    f"got {type(extras).__name__}."
                )
            if "shader" in extras and extras["shader"] is not None:
                if not isinstance(extras["shader"], str):
                    raise InputValidationError(
                        f"Invalid glTF input: {prefix}.extras.shader must be a string, "
                        f"got {type(extras['shader']).__name__}."
                    )
            if "properties" in extras and extras["properties"] is not None:
                props = extras["properties"]
                if not isinstance(props, dict):
                    raise InputValidationError(
                        f"Invalid glTF input: {prefix}.extras.properties must be an object, "
                        f"got {type(props).__name__}."
                    )
                if not all(isinstance(k, str) for k in props):
                    raise InputValidationError(
                        f"Invalid glTF input: {prefix}.extras.properties keys must be strings."
                    )


def _extract_material_shader(gltf_material: Mapping[str, Any]) -> str | None:
    extras = gltf_material.get("extras")
    if isinstance(extras, Mapping):
        shader = extras.get("shader")
        if isinstance(shader, str) and shader.strip():
            return shader.strip()
    return None


def _extension_name(rules: RuleSet) -> str:
    return rules.target_spec if rules.target_spec else rules.target_shader


def _ensure_extension_dict(
    material: dict[str, Any],
    ext_name: str,
) -> dict[str, Any]:
    extensions = material.get("extensions")
    if not isinstance(extensions, dict):
        extensions = {}
        material["extensions"] = extensions
    ext_obj = extensions.get(ext_name)
    if not isinstance(ext_obj, dict):
        ext_obj = {}
        if ext_name == "VRMC_materials_mtoon":
            ext_obj["specVersion"] = "1.0"
        extensions[ext_name] = ext_obj
    return ext_obj


def _write_target_property(
    material: dict[str, Any],
    target_name: str,
    value: Any,
    ext_name: str,
) -> tuple[str, bool]:
    """Write a converted target property into ``material`` and return (path, used_ext)."""
    val_copy = copy.deepcopy(value)

    if target_name in _GLTF_PBR_TARGETS:
        pbr = material.get("pbrMetallicRoughness")
        if not isinstance(pbr, dict):
            pbr = {}
            material["pbrMetallicRoughness"] = pbr
        pbr[target_name] = val_copy
        return f"pbrMetallicRoughness.{target_name}", False

    if target_name in _GLTF_TOP_LEVEL_TARGETS:
        material[target_name] = val_copy
        return target_name, False

    if target_name == "normalTextureScale":
        normal_tex = material.get("normalTexture")
        if isinstance(normal_tex, dict):
            normal_tex["scale"] = val_copy
            return "normalTexture.scale", False
        ext_obj = _ensure_extension_dict(material, ext_name)
        ext_obj[target_name] = val_copy
        return f"extensions.{ext_name}.{target_name}", True

    ext_obj = _ensure_extension_dict(material, ext_name)
    ext_obj[target_name] = val_copy
    return f"extensions.{ext_name}.{target_name}", True


def _apply_single_material(
    material: dict[str, Any],
    index: int,
    rules: RuleSet,
) -> tuple[dict[str, Any], dict[str, Any], bool]:
    """Convert one matched glTF material dict (already deep-copied)."""
    ext_name = _extension_name(rules)
    source_shader = _extract_material_shader(material) or rules.source_shader

    orig_extras = material.get("extras")
    orig_extra_props: dict[str, Any] = (
        dict(orig_extras["properties"])
        if isinstance(orig_extras, dict)
        and isinstance(orig_extras.get("properties"), dict)
        else {}
    )

    adapted = from_gltf_material(material, default_shader=source_shader)
    result = convert_material(adapted, rules)

    transformed_by_source: dict[str, TransformedItem] = {
        item.source: item for item in result.transformed
    }
    unmapped_by_source = {item.source: item for item in result.unmapped}

    # Filter unmapped items: keep all items from extras.properties and any
    # transform_failed items; ignore core glTF fields that were only synthesized
    # by from_gltf_material and are not mentioned in the rule table.
    reported_unmapped = [
        item.to_dict()
        for item in result.unmapped
        if item.source in orig_extra_props or item.reason != "not_in_rules"
    ]

    # Collect operations to apply. Apply normalTexture before normalTextureScale
    # so that normalTexture.scale updates the newly written normalTexture dict.
    source_keys = list(adapted.get("properties", {}).keys())
    deferred_keys: list[str] = []
    ordered_keys: list[str] = []
    for key in source_keys:
        rule = rules.get_rule_for_shader(key, source_shader)
        if rule is not None and rule.target == "normalTextureScale":
            deferred_keys.append(key)
        else:
            ordered_keys.append(key)
    ordered_keys.extend(deferred_keys)

    used_extension = False
    changes: list[dict[str, Any]] = []
    handled_extra_keys: set[str] = set()
    warnings = list(result.warnings)

    for source_key in ordered_keys:
        if source_key in unmapped_by_source:
            continue

        rule = rules.get_rule_for_shader(source_key, source_shader)
        if rule is None:
            continue

        from_extras = source_key in orig_extra_props
        source_path = (
            f"extras.properties.{source_key}"
            if from_extras
            else _SYNTHESIZED_SOURCE_PATHS.get(source_key, source_key)
        )
        before_val = copy.deepcopy(adapted["properties"][source_key])

        if rule.transform == "drop":
            if from_extras:
                handled_extra_keys.add(source_key)
            t_item = transformed_by_source.get(source_key)
            reason = (
                t_item.reason
                if t_item is not None and t_item.reason is not None
                else (rule.reason or "dropped by rule")
            )
            changes.append(
                {
                    "source_property": source_key,
                    "source_path": source_path,
                    "target_property": None,
                    "target_path": None,
                    "action": "dropped",
                    "transform": "drop",
                    "before": before_val,
                    "after": None,
                    "detail": t_item.detail if t_item is not None else reason,
                    "reason": reason,
                }
            )
            continue

        assert rule.target is not None
        if source_key in transformed_by_source:
            t_item = transformed_by_source[source_key]
            after_val = copy.deepcopy(t_item.after)
            detail = t_item.detail
            action = "transformed"
        else:
            after_val = copy.deepcopy(result.converted["properties"][rule.target])
            detail = None
            action = "copied"

        target_path, wrote_ext = _write_target_property(
            material, rule.target, after_val, ext_name
        )
        if wrote_ext:
            used_extension = True
            if rule.target == "normalTextureScale":
                warnings.append(
                    "normalTextureScale written to extension because normalTexture is absent."
                )

        if from_extras:
            handled_extra_keys.add(source_key)

        path_changed = source_path != target_path
        value_changed = not _values_equal(before_val, after_val)

        if path_changed or value_changed:
            if detail is None:
                detail = f"copied from {source_path} to {target_path}"
            changes.append(
                {
                    "source_property": source_key,
                    "source_path": source_path,
                    "target_property": rule.target,
                    "target_path": target_path,
                    "action": action,
                    "transform": rule.transform,
                    "before": before_val,
                    "after": copy.deepcopy(after_val),
                    "detail": detail,
                }
            )

    # Update extras: update shader name, remove converted/dropped properties,
    # and preserve all unmapped properties and unrelated extras fields.
    extras = material.get("extras")
    if not isinstance(extras, dict):
        extras = {}
        material["extras"] = extras
    extras["shader"] = rules.target_shader

    if isinstance(extras.get("properties"), dict):
        remaining_props = {
            k: v
            for k, v in extras["properties"].items()
            if k not in handled_extra_keys
        }
        if remaining_props:
            extras["properties"] = remaining_props
        elif handled_extra_keys:
            del extras["properties"]

    matched_variant = rules.match_variant(source_shader)
    mat_report: dict[str, Any] = {
        "index": index,
        "name": material.get("name"),
        "source_shader": source_shader,
        "matched_shader_variant": (
            matched_variant.shader if matched_variant is not None else None
        ),
        "target_shader": rules.target_shader,
        "changes": changes,
        "unmapped": reported_unmapped,
        "warnings": warnings,
    }
    return material, mat_report, used_extension


def apply_rules_to_gltf(
    gltf: Any,
    rules: RuleSet,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Apply ``rules`` to a glTF JSON dict without mutating the input.

    Parameters
    ----------
    gltf:
        Decoded glTF JSON dictionary containing a ``materials`` list.
    rules:
        Validated ``RuleSet`` loaded via ``convert_rules.load_rules`` or
        ``convert_rules.parse_rules``.

    Returns
    -------
    tuple[dict[str, Any], dict[str, Any]]
        ``(converted_gltf, diff_report)``. Neither shares mutable references
        with ``gltf``.
    """
    validate_gltf(gltf)
    if not isinstance(rules, RuleSet):
        raise InputValidationError(
            f"rules must be a RuleSet instance, got {type(rules).__name__}."
        )

    converted_gltf: dict[str, Any] = copy.deepcopy(gltf)
    ext_name = _extension_name(rules)

    material_reports: list[dict[str, Any]] = []
    skipped_materials: list[dict[str, Any]] = []
    any_extension_used = False

    for idx, mat in enumerate(converted_gltf["materials"]):
        shader = _extract_material_shader(mat)
        if shader is None or not rules.matches_shader(shader):
            reason = (
                "no_shader_specified" if shader is None else "shader_not_matched"
            )
            skipped_materials.append(
                {
                    "index": idx,
                    "name": mat.get("name"),
                    "shader": shader,
                    "reason": reason,
                }
            )
            continue

        updated_mat, mat_report, used_ext = _apply_single_material(mat, idx, rules)
        converted_gltf["materials"][idx] = updated_mat
        material_reports.append(mat_report)
        if used_ext:
            any_extension_used = True

    if any_extension_used:
        ext_used = converted_gltf.get("extensionsUsed")
        if ext_used is None:
            converted_gltf["extensionsUsed"] = [ext_name]
        elif ext_name not in ext_used:
            ext_used.append(ext_name)

    total_changes = sum(len(m["changes"]) for m in material_reports)
    total_dropped = sum(
        1
        for m in material_reports
        for c in m["changes"]
        if c["action"] == "dropped"
    )
    total_unmapped = sum(len(m["unmapped"]) for m in material_reports)

    diff_report: dict[str, Any] = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "source_shader": rules.source_shader,
        "target_shader": rules.target_shader,
        "target_spec": rules.target_spec,
        "summary": {
            "total_materials": len(converted_gltf["materials"]),
            "converted_materials": len(material_reports),
            "skipped_materials": len(skipped_materials),
            "total_changes": total_changes,
            "total_dropped": total_dropped,
            "total_unmapped": total_unmapped,
        },
        "materials": material_reports,
        "skipped_materials": skipped_materials,
    }
    return converted_gltf, diff_report


def _validate_dry_run_paths(
    input_path: Path,
    output_path: Path,
    report_path: Path,
) -> None:
    in_resolved = input_path.resolve()
    out_resolved = output_path.resolve()
    rep_resolved = report_path.resolve()

    if out_resolved == in_resolved:
        raise InputValidationError(
            f"Dry-run safety error: output path '{output_path}' must not overwrite "
            f"input file '{input_path}'."
        )
    if rep_resolved == in_resolved:
        raise InputValidationError(
            f"Dry-run safety error: report path '{report_path}' must not overwrite "
            f"input file '{input_path}'."
        )
    if out_resolved == rep_resolved:
        raise InputValidationError(
            f"Dry-run safety error: output path '{output_path}' and report path "
            f"'{report_path}' must be separate files."
        )


def dry_run_convert_file(
    input_path: str | Path,
    output_path: str | Path,
    report_path: str | Path,
    rules_path: str | Path | None = None,
    *,
    indent: int = 2,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run a dry-run conversion from disk and write separate output/report JSON files.

    Never overwrites ``input_path``. If reading, rule loading, validation,
    conversion, or JSON serialization fails, raises ``InputValidationError`` or
    ``RuleLoadError`` without creating or modifying any output files.
    """
    in_path = Path(input_path)
    out_path = Path(output_path)
    rep_path = Path(report_path)

    _validate_dry_run_paths(in_path, out_path, rep_path)

    resolved_rules_path = (
        Path(rules_path)
        if rules_path is not None
        else resolve_rules_path("lilToon", "MToon")
    )
    rules = load_rules(resolved_rules_path)

    try:
        raw_text = in_path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise InputValidationError(
            f"Failed to read input glTF JSON '{in_path}': {exc}"
        ) from exc

    try:
        gltf_data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise InputValidationError(
            f"Invalid JSON in input file '{in_path}' "
            f"(line {exc.lineno}, col {exc.colno}): {exc.msg}"
        ) from exc

    converted_gltf, diff_report = apply_rules_to_gltf(gltf_data, rules)

    # Serialize completely in memory before touching disk so partial outputs
    # are never written if serialization fails.
    try:
        converted_text = (
            json.dumps(
                converted_gltf,
                indent=indent,
                ensure_ascii=False,
                allow_nan=False,
            )
            + "\n"
        )
        report_text = (
            json.dumps(
                diff_report,
                indent=indent,
                ensure_ascii=False,
                allow_nan=False,
            )
            + "\n"
        )
    except (TypeError, ValueError) as exc:
        raise InputValidationError(
            f"Failed to serialize conversion output to JSON: {exc}"
        ) from exc

    out_path.parent.mkdir(parents=True, exist_ok=True)
    rep_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(converted_text, encoding="utf-8")
    rep_path.write_text(report_text, encoding="utf-8")

    return converted_gltf, diff_report


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="convert_apply.py",
        description=(
            "Dry-run conversion of glTF JSON materials using a vrm-convert "
            "rule table. Writes converted glTF JSON and a JSON diff report to "
            "separate files without modifying the input file."
        ),
    )
    parser.add_argument(
        "input",
        help="Path to the input glTF JSON file.",
    )
    parser.add_argument(
        "-r",
        "--rules",
        default=None,
        help=(
            "Path to the conversion rule table JSON "
            "(default: rules/liltoon_to_mtoon.json)."
        ),
    )
    parser.add_argument(
        "-o",
        "--output",
        default=None,
        help=(
            "Output path for the converted glTF JSON "
            "(default: <input_dir>/<input_stem>.converted.json)."
        ),
    )
    parser.add_argument(
        "--report",
        default=None,
        help=(
            "Output path for the conversion diff report JSON "
            "(default: <input_dir>/<input_stem>.diff.json)."
        ),
    )
    parser.add_argument(
        "--indent",
        type=int,
        default=2,
        help="JSON indentation spaces for output files (default: 2).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point. Returns 0 on success, non-zero on error."""
    parser = _build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    in_path = Path(args.input)
    out_path = (
        Path(args.output)
        if args.output is not None
        else in_path.with_name(f"{in_path.stem}.converted.json")
    )
    rep_path = (
        Path(args.report)
        if args.report is not None
        else in_path.with_name(f"{in_path.stem}.diff.json")
    )

    try:
        _, diff_report = dry_run_convert_file(
            input_path=in_path,
            output_path=out_path,
            report_path=rep_path,
            rules_path=args.rules,
            indent=args.indent,
        )
    except (InputValidationError, RuleLoadError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    summary = diff_report["summary"]
    print(
        f"Dry-run conversion complete: "
        f"{summary['converted_materials']}/{summary['total_materials']} materials converted, "
        f"{summary['skipped_materials']} skipped, "
        f"{summary['total_changes']} property changes "
        f"({summary['total_dropped']} dropped, {summary['total_unmapped']} unmapped)."
    )
    print(f"Converted JSON: {out_path}")
    print(f"Diff report:    {rep_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())