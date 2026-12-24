"""Himorogi preset-driven multi-stage glTF/VRM pipeline executor and CLI.

Chains existing glTF-JSON-level ``vrm-convert`` / Himorogi modules in order
according to external JSON preset definitions (default:
``rules/pipeline_presets.json``), without reimplementing any conversion logic
or modifying any existing module.

Supported Stages
----------------
Read-only inspection stages (repeatable):
- ``lint``            : ``vrm_lint.lint_gltf``
- ``verify``          : ``vrm_output_verify.verify_gltf``

Conversion stages (delegates directly to each module's public API):
- ``convert``         : ``convert_rules.load_rules`` + ``convert_apply.apply_rules_to_gltf``
- ``mtoon``           : ``convert_mtoon.convert_gltf_to_mtoon``
- ``twist``           : ``convert_twist.generate_twist_bones``
- ``expressions``     : ``convert_expressions.map_expressions``
- ``expressions-v0``  : ``convert_expressions_v0.map_expressions_v0``
- ``expression-fill`` : ``convert_expression_fill.fill_missing_expressions``
- ``annotate``        : ``convert_annotate.annotate_gltf``
- ``springbone``      : ``convert_springbone.generate_springbones``
- ``skirt-collider``  : ``convert_skirt_collider.generate_skirt_colliders``
- ``version``         : ``convert_version.convert_version``

Safety & Failure Semantics
--------------------------
- **Pre-execution validation**: Unknown presets, non-existent stage names,
  invalid stage options, invalid stage orderings, and forbidden output path
  collisions are rejected *before* executing any stage and before creating any
  output files (``PresetValidationError`` / ``PipelineInputError``, CLI exit
  code ``2``).
- **Strict input immutability**: Input dicts and files are never mutated;
  each stage receives an isolated ``copy.deepcopy`` of the current glTF state.
- **Fail-fast middle-stage halt**: If stage ``k`` fails (exception or strict
  ``lint`` / ``verify`` failure), execution stops immediately at stage ``k``,
  remaining stages are marked ``skipped``, the report explicitly identifies
  which stage failed and why, and the final output file is NOT created (CLI
  exit code ``1``). Intermediate files never target the input file path.

Python standard library only; no network access.
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import convert_annotate
import convert_apply
import convert_expression_fill
import convert_expressions
import convert_expressions_v0
import convert_mtoon
import convert_rules
import convert_skirt_collider
import convert_springbone
import convert_twist
import convert_version
import glb_io
import himorogi_overrides
import vrm_lint
import vrm_output_verify

SCHEMA_VERSION = 1
REPORT_SCHEMA_VERSION = 1

_MODULE_DIR = Path(__file__).resolve().parent
DEFAULT_PRESETS_PATH = _MODULE_DIR / "rules" / "pipeline_presets.json"
DEFAULT_PRESET_NAME = "default"

EXIT_OK = 0
EXIT_STAGE_FAILED = 1
EXIT_VALIDATION_ERROR = 2

SUPPORTED_STAGES: tuple[str, ...] = (
    "lint",
    "verify",
    "convert",
    "mtoon",
    "twist",
    "expressions",
    "expressions-v0",
    "expression-fill",
    "annotate",
    "springbone",
    "skirt-collider",
    "version",
)

_SUPPORTED_STAGE_SET: frozenset[str] = frozenset(SUPPORTED_STAGES)

READ_ONLY_STAGES: frozenset[str] = frozenset({"lint", "verify"})

# Stages tied to a specific VRM specification version.
VRM0_ONLY_STAGES: frozenset[str] = frozenset({"expressions-v0"})
VRM1_ONLY_STAGES: frozenset[str] = frozenset(
    {
        "expressions",
        "expression-fill",
        "mtoon",
        "annotate",
        "springbone",
        "skirt-collider",
    }
)

# Repeatable stages (read-only diagnostics and explicit version transitions).
_REPEATABLE_STAGES: frozenset[str] = frozenset({"lint", "verify", "version"})

_VALID_VERSION_TARGETS: frozenset[str] = frozenset({"1.0", "0.x", "auto"})

_ALLOWED_STAGE_ENTRY_KEYS: frozenset[str] = frozenset({"stage", "options", "description"})
_ALLOWED_PRESET_KEYS: frozenset[str] = frozenset({"description", "stages"})

_MTOON_OPTION_KEYS: frozenset[str] = frozenset(
    {
        "shade_darken_factor",
        "shading_shift_factor",
        "shading_toony_factor",
        "gi_equalization_factor",
        "outline_width_mode",
        "outline_width_factor",
        "outline_color_darken_factor",
        "outline_lighting_mix_factor",
        "transparent_with_z_write",
        "render_queue_offset_number",
    }
)

_STAGE_ALLOWED_OPTIONS: dict[str, frozenset[str]] = {
    "lint": frozenset({"config_path", "fail_on_error"}),
    "verify": frozenset({"fail_on_issue"}),
    "convert": frozenset({"rules_path", "source_shader", "target_shader"}),
    "mtoon": _MTOON_OPTION_KEYS,
    "twist": frozenset(
        {"chains", "twist_count", "skin_index", "emit_constraints", "interpolation"}
    ),
    "expressions": frozenset(
        {"dictionary_path", "confidence_threshold", "proposal_threshold"}
    ),
    "expressions-v0": frozenset(
        {
            "dictionary_path",
            "v0_mapping_path",
            "confidence_threshold",
            "proposal_threshold",
        }
    ),
    "expression-fill": frozenset(
        {"rules_path", "target_presets", "use_previous_mapping_report"}
    ),
    "annotate": frozenset(
        {"config_path", "generate_first_person", "generate_colliders"}
    ),
    "springbone": frozenset(
        {"presets_path", "categories", "link_existing_collider_groups"}
    ),
    "skirt-collider": frozenset({"config_path"}),
    "version": frozenset({"target_version", "mapping_path"}),
}


class PipelineError(ValueError):
    """Base error for Himorogi pipeline validation and I/O failures."""


class PresetValidationError(PipelineError):
    """Raised when a presets config, preset name, stage name, option, or order is invalid."""


class PipelineInputError(PipelineError):
    """Raised when pipeline input, output paths, or CLI arguments are invalid."""


# ---------------------------------------------------------------------------
# Low-level helpers
# ---------------------------------------------------------------------------


def _is_int_not_bool(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _validate_indent(indent: Any) -> int:
    if not _is_int_not_bool(indent) or indent < 0:
        raise PipelineInputError(
            f"indent must be a non-negative integer, got {indent!r}."
        )
    return int(indent)


def _validate_optional_path_str(value: Any, *, field_name: str, context: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise PresetValidationError(
            f"{context}: option '{field_name}' must be a non-empty path string or null."
        )
    return value


def _validate_bool_opt(value: Any, *, field_name: str, context: str) -> bool:
    if not isinstance(value, bool):
        raise PresetValidationError(
            f"{context}: option '{field_name}' must be a boolean, got {type(value).__name__}."
        )
    return value


def _validate_nonempty_str_list(
    value: Any, *, field_name: str, context: str
) -> list[str]:
    if not isinstance(value, list) or not value:
        raise PresetValidationError(
            f"{context}: option '{field_name}' must be a non-empty list of strings."
        )
    out: list[str] = []
    for idx, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            raise PresetValidationError(
                f"{context}: option '{field_name}[{idx}]' must be a non-empty string."
            )
        out.append(item)
    return out


def _norm_path_key(path: Path) -> str:
    try:
        resolved = path.resolve(strict=False)
    except OSError:
        resolved = Path(os.path.abspath(str(path)))
    return os.path.normcase(os.path.abspath(str(resolved)))


def _same_path(a: Path, b: Path) -> bool:
    if _norm_path_key(a) == _norm_path_key(b):
        return True
    try:
        if a.exists() and b.exists():
            return os.path.samefile(a, b)
    except OSError:
        pass
    return False


def _resolve_option_path(
    raw_path: str | None,
    *,
    presets_base_dir: Path | None,
) -> Path | None:
    if raw_path is None:
        return None
    p = Path(raw_path)
    if p.is_absolute():
        return p
    if presets_base_dir is not None:
        candidate = presets_base_dir / p
        if candidate.exists():
            return candidate
    repo_candidate = _MODULE_DIR / p
    if repo_candidate.exists():
        return repo_candidate
    if presets_base_dir is not None:
        return presets_base_dir / p
    return p


def _load_json_file(path: Path, *, label: str, error_cls: type[PipelineError]) -> Any:
    if not path.exists():
        raise error_cls(f"{label} file not found: '{path}'.")
    if not path.is_file():
        raise error_cls(f"{label} path is not a regular file: '{path}'.")
    try:
        raw_text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise error_cls(f"Failed to read {label} '{path}': {exc}") from exc
    try:
        return json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise error_cls(
            f"Invalid JSON in {label} '{path}' "
            f"(line {exc.lineno}, col {exc.colno}): {exc.msg}"
        ) from exc


def _serialize_json(data: Any, *, indent: int, label: str) -> str:
    try:
        return (
            json.dumps(
                data,
                indent=indent,
                ensure_ascii=False,
                allow_nan=False,
            )
            + "\n"
        )
    except (TypeError, ValueError) as exc:
        raise PipelineInputError(
            f"Failed to serialize {label} to JSON: {exc}"
        ) from exc


def _write_text_files(files: Sequence[tuple[Path, str]]) -> None:
    for target, payload in files:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(payload, encoding="utf-8")


def _write_binary_files(files: Sequence[tuple[Path, bytes]]) -> None:
    for target, payload in files:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)


# ---------------------------------------------------------------------------
# Pre-execution Preset & Stage-Order Validation
# ---------------------------------------------------------------------------


def validate_stage_options(
    stage: str,
    options: Any,
    *,
    context: str = "",
) -> dict[str, Any]:
    """Validate and normalize per-stage option dict before execution."""
    prefix = context or f"stage '{stage}'"
    if stage not in _SUPPORTED_STAGE_SET:
        raise PresetValidationError(
            f"{prefix}: unknown stage '{stage}'. "
            f"Supported stages: {', '.join(SUPPORTED_STAGES)}."
        )
    if options is None:
        raw_opts: dict[str, Any] = {}
    elif isinstance(options, Mapping):
        raw_opts = copy.deepcopy(dict(options))
    else:
        raise PresetValidationError(
            f"{prefix}: 'options' must be a JSON object (dict), "
            f"got {type(options).__name__}."
        )

    allowed = _STAGE_ALLOWED_OPTIONS[stage]
    unknown_keys = sorted(k for k in raw_opts if k not in allowed)
    if unknown_keys:
        raise PresetValidationError(
            f"{prefix}: unknown option(s) {unknown_keys} for stage '{stage}'. "
            f"Allowed options: {sorted(allowed)}."
        )

    normalized: dict[str, Any] = {}

    if stage == "lint":
        if "config_path" in raw_opts:
            normalized["config_path"] = _validate_optional_path_str(
                raw_opts["config_path"], field_name="config_path", context=prefix
            )
        normalized["fail_on_error"] = _validate_bool_opt(
            raw_opts.get("fail_on_error", False),
            field_name="fail_on_error",
            context=prefix,
        )

    elif stage == "verify":
        normalized["fail_on_issue"] = _validate_bool_opt(
            raw_opts.get("fail_on_issue", True),
            field_name="fail_on_issue",
            context=prefix,
        )

    elif stage == "convert":
        if "rules_path" in raw_opts:
            normalized["rules_path"] = _validate_optional_path_str(
                raw_opts["rules_path"], field_name="rules_path", context=prefix
            )
        if "source_shader" in raw_opts:
            src = raw_opts["source_shader"]
            if not isinstance(src, str) or not src.strip():
                raise PresetValidationError(
                    f"{prefix}: option 'source_shader' must be a non-empty string."
                )
            normalized["source_shader"] = src
        if "target_shader" in raw_opts:
            dst = raw_opts["target_shader"]
            if not isinstance(dst, str) or not dst.strip():
                raise PresetValidationError(
                    f"{prefix}: option 'target_shader' must be a non-empty string."
                )
            normalized["target_shader"] = dst

    elif stage == "mtoon":
        try:
            mtoon_opts = convert_mtoon.MToonConversionOptions(**raw_opts)
            convert_mtoon.validate_options(mtoon_opts)
        except (TypeError, convert_mtoon.MToonValidationError) as exc:
            raise PresetValidationError(
                f"{prefix}: invalid MToon options: {exc}"
            ) from exc
        normalized = copy.deepcopy(raw_opts)

    elif stage == "twist":
        if "chains" in raw_opts:
            normalized["chains"] = _validate_nonempty_str_list(
                raw_opts["chains"], field_name="chains", context=prefix
            )
        if "twist_count" in raw_opts:
            tc = raw_opts["twist_count"]
            if not _is_int_not_bool(tc) or not (
                convert_twist.MIN_TWIST_COUNT <= tc <= convert_twist.MAX_TWIST_COUNT
            ):
                raise PresetValidationError(
                    f"{prefix}: option 'twist_count' must be an integer between "
                    f"{convert_twist.MIN_TWIST_COUNT} and "
                    f"{convert_twist.MAX_TWIST_COUNT}, got {tc!r}."
                )
            normalized["twist_count"] = int(tc)
        if "skin_index" in raw_opts:
            si = raw_opts["skin_index"]
            if si is not None and (not _is_int_not_bool(si) or si < 0):
                raise PresetValidationError(
                    f"{prefix}: option 'skin_index' must be a non-negative integer "
                    f"or null, got {si!r}."
                )
            normalized["skin_index"] = int(si) if si is not None else None
        if "emit_constraints" in raw_opts:
            normalized["emit_constraints"] = _validate_bool_opt(
                raw_opts["emit_constraints"],
                field_name="emit_constraints",
                context=prefix,
            )
        if "interpolation" in raw_opts:
            interp = raw_opts["interpolation"]
            if (
                not isinstance(interp, str)
                or interp not in convert_twist.SUPPORTED_INTERPOLATIONS
            ):
                raise PresetValidationError(
                    f"{prefix}: option 'interpolation' must be one of "
                    f"{sorted(convert_twist.SUPPORTED_INTERPOLATIONS)}, got {interp!r}."
                )
            normalized["interpolation"] = interp

    elif stage in ("expressions", "expressions-v0"):
        if "dictionary_path" in raw_opts:
            normalized["dictionary_path"] = _validate_optional_path_str(
                raw_opts["dictionary_path"],
                field_name="dictionary_path",
                context=prefix,
            )
        if stage == "expressions-v0" and "v0_mapping_path" in raw_opts:
            normalized["v0_mapping_path"] = _validate_optional_path_str(
                raw_opts["v0_mapping_path"],
                field_name="v0_mapping_path",
                context=prefix,
            )
        conf = raw_opts.get(
            "confidence_threshold", convert_expressions.DEFAULT_AUTO_APPLY_THRESHOLD
        )
        prop = raw_opts.get(
            "proposal_threshold", convert_expressions.DEFAULT_PROPOSAL_THRESHOLD
        )
        if not _is_finite_number(conf) or not (0.0 <= float(conf) <= 1.0):
            raise PresetValidationError(
                f"{prefix}: option 'confidence_threshold' must be in [0.0, 1.0], got {conf!r}."
            )
        if not _is_finite_number(prop) or not (0.0 <= float(prop) <= 1.0):
            raise PresetValidationError(
                f"{prefix}: option 'proposal_threshold' must be in [0.0, 1.0], got {prop!r}."
            )
        if float(prop) > float(conf):
            raise PresetValidationError(
                f"{prefix}: option 'proposal_threshold' ({prop}) must not exceed "
                f"'confidence_threshold' ({conf})."
            )
        if "confidence_threshold" in raw_opts:
            normalized["confidence_threshold"] = float(conf)
        if "proposal_threshold" in raw_opts:
            normalized["proposal_threshold"] = float(prop)

    elif stage == "expression-fill":
        if "rules_path" in raw_opts:
            normalized["rules_path"] = _validate_optional_path_str(
                raw_opts["rules_path"], field_name="rules_path", context=prefix
            )
        if "target_presets" in raw_opts:
            tp = raw_opts["target_presets"]
            if tp is None:
                normalized["target_presets"] = None
            else:
                normalized["target_presets"] = _validate_nonempty_str_list(
                    tp, field_name="target_presets", context=prefix
                )
        if "use_previous_mapping_report" in raw_opts:
            normalized["use_previous_mapping_report"] = _validate_bool_opt(
                raw_opts["use_previous_mapping_report"],
                field_name="use_previous_mapping_report",
                context=prefix,
            )

    elif stage == "annotate":
        if "config_path" in raw_opts:
            normalized["config_path"] = _validate_optional_path_str(
                raw_opts["config_path"], field_name="config_path", context=prefix
            )
        if "generate_first_person" in raw_opts:
            normalized["generate_first_person"] = _validate_bool_opt(
                raw_opts["generate_first_person"],
                field_name="generate_first_person",
                context=prefix,
            )
        if "generate_colliders" in raw_opts:
            normalized["generate_colliders"] = _validate_bool_opt(
                raw_opts["generate_colliders"],
                field_name="generate_colliders",
                context=prefix,
            )

    elif stage == "springbone":
        if "presets_path" in raw_opts:
            normalized["presets_path"] = _validate_optional_path_str(
                raw_opts["presets_path"], field_name="presets_path", context=prefix
            )
        if "categories" in raw_opts:
            cats = raw_opts["categories"]
            if cats is None:
                normalized["categories"] = None
            else:
                normalized["categories"] = _validate_nonempty_str_list(
                    cats, field_name="categories", context=prefix
                )
        if "link_existing_collider_groups" in raw_opts:
            lcg = raw_opts["link_existing_collider_groups"]
            if lcg is None:
                normalized["link_existing_collider_groups"] = None
            else:
                normalized["link_existing_collider_groups"] = _validate_bool_opt(
                    lcg,
                    field_name="link_existing_collider_groups",
                    context=prefix,
                )

    elif stage == "skirt-collider":
        if "config_path" in raw_opts:
            normalized["config_path"] = _validate_optional_path_str(
                raw_opts["config_path"], field_name="config_path", context=prefix
            )

    elif stage == "version":
        target = raw_opts.get("target_version", "auto")
        if not isinstance(target, str) or target.strip().lower() not in _VALID_VERSION_TARGETS:
            raise PresetValidationError(
                f"{prefix}: option 'target_version' must be one of "
                f"{sorted(_VALID_VERSION_TARGETS)}, got {target!r}."
            )
        normalized["target_version"] = target.strip().lower()
        if "mapping_path" in raw_opts:
            normalized["mapping_path"] = _validate_optional_path_str(
                raw_opts["mapping_path"], field_name="mapping_path", context=prefix
            )

    return normalized


def _validate_stage_order(
    preset_name: str,
    stages: Sequence[Mapping[str, Any]],
) -> None:
    """Validate stage ordering and VRM-version domain consistency before execution.

    Ordering rules enforced:
    1. Non-repeatable conversion stages may appear at most once in a preset.
    2. When both ``expressions`` and ``expression-fill`` are present,
       ``expressions`` must run before ``expression-fill``.
    3. When both ``convert`` (dedicated lilToon rules) and ``mtoon``
       (generic standard PBR fallback) are present, ``convert`` must run
       before ``mtoon``.
    4. VRM 0.x-only stages (``expressions-v0``) and VRM 1.0-only stages
       (``expressions``, ``expression-fill``, ``mtoon``, ``annotate``,
       ``springbone``, ``skirt-collider``) must match the active VRM version
       domain across any ``version`` transitions.
    5. Consecutive ``version`` stages targeting the same explicit VRM version
       (e.g. ``version(1.0) -> version(1.0)``) are rejected.
    """
    seen_non_repeatable: dict[str, int] = {}
    stage_positions: dict[str, list[int]] = {}
    for idx, entry in enumerate(stages):
        st = entry["stage"]
        stage_positions.setdefault(st, []).append(idx)
        if st not in _REPEATABLE_STAGES:
            if st in seen_non_repeatable:
                prev = seen_non_repeatable[st]
                raise PresetValidationError(
                    f"Preset '{preset_name}': duplicate conversion stage '{st}' "
                    f"at step {idx + 1} (already appears at step {prev + 1})."
                )
            seen_non_repeatable[st] = idx

    # Dependency order: expressions -> expression-fill
    if "expression-fill" in stage_positions and "expressions" in stage_positions:
        fill_idx = stage_positions["expression-fill"][0]
        expr_idx = stage_positions["expressions"][0]
        if fill_idx < expr_idx:
            raise PresetValidationError(
                f"Preset '{preset_name}': invalid stage order — "
                f"'expression-fill' (step {fill_idx + 1}) must come AFTER "
                f"'expressions' (step {expr_idx + 1})."
            )

    # Dependency order: convert -> mtoon
    if "mtoon" in stage_positions and "convert" in stage_positions:
        mtoon_idx = stage_positions["mtoon"][0]
        conv_idx = stage_positions["convert"][0]
        if mtoon_idx < conv_idx:
            raise PresetValidationError(
                f"Preset '{preset_name}': invalid stage order — "
                f"'mtoon' (step {mtoon_idx + 1}) must come AFTER "
                f"'convert' (step {conv_idx + 1}) so dedicated shader rules "
                "run before generic PBR conversion."
            )

    # VRM version domain tracking across the pipeline
    active_version: str | None = None
    prev_explicit_version_target: str | None = None

    for idx, entry in enumerate(stages):
        st = entry["stage"]
        opts = entry["options"]
        step = idx + 1

        if st in VRM0_ONLY_STAGES:
            if active_version == "1.0":
                raise PresetValidationError(
                    f"Preset '{preset_name}': invalid stage order at step {step} — "
                    f"VRM 0.x stage '{st}' cannot run while pipeline data is VRM 1.0."
                )
            active_version = "0.x"
            prev_explicit_version_target = None

        elif st in VRM1_ONLY_STAGES:
            if active_version == "0.x":
                raise PresetValidationError(
                    f"Preset '{preset_name}': invalid stage order at step {step} — "
                    f"VRM 1.0 stage '{st}' cannot run while pipeline data is VRM 0.x."
                )
            active_version = "1.0"
            prev_explicit_version_target = None

        elif st == "version":
            target = opts.get("target_version", "auto")
            if target == "1.0":
                if active_version == "1.0":
                    raise PresetValidationError(
                        f"Preset '{preset_name}': invalid stage order at step {step} — "
                        "cannot run 'version' (target_version='1.0') after VRM 1.0-only "
                        "stage(s) or an earlier VRM 1.0 conversion."
                    )
                if prev_explicit_version_target == "1.0":
                    raise PresetValidationError(
                        f"Preset '{preset_name}': redundant consecutive 'version' "
                        f"to '1.0' at step {step}."
                    )
                active_version = "1.0"
                prev_explicit_version_target = "1.0"
            elif target == "0.x":
                if active_version == "0.x":
                    raise PresetValidationError(
                        f"Preset '{preset_name}': invalid stage order at step {step} — "
                        "cannot run 'version' (target_version='0.x') after VRM 0.x-only "
                        "stage(s) or an earlier VRM 0.x conversion."
                    )
                if prev_explicit_version_target == "0.x":
                    raise PresetValidationError(
                        f"Preset '{preset_name}': redundant consecutive 'version' "
                        f"to '0.x' at step {step}."
                    )
                active_version = "0.x"
                prev_explicit_version_target = "0.x"
            else:
                if active_version == "1.0":
                    active_version = "0.x"
                elif active_version == "0.x":
                    active_version = "1.0"
                prev_explicit_version_target = None


def validate_preset_definition(
    preset_name: str,
    preset_def: Any,
) -> dict[str, Any]:
    """Validate a single preset definition (stages, options, and stage order)."""
    if not isinstance(preset_name, str) or not preset_name.strip():
        raise PresetValidationError("Preset name must be a non-empty string.")
    if not isinstance(preset_def, Mapping):
        raise PresetValidationError(
            f"Preset '{preset_name}' must be a JSON object (dict), "
            f"got {type(preset_def).__name__}."
        )

    unknown_preset_keys = sorted(
        k for k in preset_def if k not in _ALLOWED_PRESET_KEYS
    )
    if unknown_preset_keys:
        raise PresetValidationError(
            f"Preset '{preset_name}': unknown key(s) {unknown_preset_keys}. "
            f"Allowed keys: {sorted(_ALLOWED_PRESET_KEYS)}."
        )

    description = preset_def.get("description", "")
    if not isinstance(description, str):
        raise PresetValidationError(
            f"Preset '{preset_name}': 'description' must be a string."
        )

    raw_stages = preset_def.get("stages")
    if not isinstance(raw_stages, list) or not raw_stages:
        raise PresetValidationError(
            f"Preset '{preset_name}': 'stages' must be a non-empty list."
        )

    normalized_stages: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw_stages):
        ctx = f"Preset '{preset_name}' step {idx + 1}"
        if not isinstance(entry, Mapping):
            raise PresetValidationError(
                f"{ctx}: stage entry must be a JSON object (dict), "
                f"got {type(entry).__name__}."
            )
        unknown_entry_keys = sorted(
            k for k in entry if k not in _ALLOWED_STAGE_ENTRY_KEYS
        )
        if unknown_entry_keys:
            raise PresetValidationError(
                f"{ctx}: unknown key(s) {unknown_entry_keys}. "
                f"Allowed keys: {sorted(_ALLOWED_STAGE_ENTRY_KEYS)}."
            )
        stage_name = entry.get("stage")
        if not isinstance(stage_name, str) or not stage_name.strip():
            raise PresetValidationError(
                f"{ctx}: required field 'stage' must be a non-empty string."
            )
        if stage_name not in _SUPPORTED_STAGE_SET:
            raise PresetValidationError(
                f"{ctx}: unknown stage '{stage_name}'. "
                f"Supported stages: {', '.join(SUPPORTED_STAGES)}."
            )
        stage_desc = entry.get("description", "")
        if not isinstance(stage_desc, str):
            raise PresetValidationError(
                f"{ctx} ('{stage_name}'): 'description' must be a string."
            )
        norm_opts = validate_stage_options(
            stage_name,
            entry.get("options"),
            context=f"{ctx} ('{stage_name}')",
        )
        normalized_stages.append(
            {
                "stage": stage_name,
                "description": stage_desc,
                "options": norm_opts,
            }
        )

    _validate_stage_order(preset_name, normalized_stages)

    return {
        "name": preset_name,
        "description": description,
        "stages": normalized_stages,
    }


def validate_presets_config(config: Any) -> dict[str, Any]:
    """Validate an entire presets configuration dictionary before execution."""
    if not isinstance(config, Mapping):
        raise PresetValidationError(
            f"Presets config must be a JSON object (dict), got {type(config).__name__}."
        )
    schema_ver = config.get("schema_version")
    if not _is_int_not_bool(schema_ver) or schema_ver != SCHEMA_VERSION:
        raise PresetValidationError(
            f"Unsupported or missing presets schema_version: {schema_ver!r} "
            f"(expected {SCHEMA_VERSION})."
        )
    desc = config.get("description", "")
    if not isinstance(desc, str):
        raise PresetValidationError("Presets config 'description' must be a string.")

    raw_presets = config.get("presets")
    if not isinstance(raw_presets, Mapping) or not raw_presets:
        raise PresetValidationError(
            "Presets config 'presets' must be a non-empty JSON object mapping "
            "preset names to preset definitions."
        )

    validated_presets: dict[str, dict[str, Any]] = {}
    for pname, pdef in raw_presets.items():
        validated_presets[pname] = validate_preset_definition(pname, pdef)

    return {
        "schema_version": SCHEMA_VERSION,
        "description": desc,
        "presets": validated_presets,
    }


def load_presets(presets_path: str | Path | None = None) -> dict[str, Any]:
    """Load and validate a pipeline presets JSON file."""
    resolved = Path(presets_path) if presets_path is not None else DEFAULT_PRESETS_PATH
    raw = _load_json_file(
        resolved, label="pipeline presets JSON", error_cls=PresetValidationError
    )
    return validate_presets_config(raw)


def resolve_preset(
    preset: str | Mapping[str, Any],
    *,
    presets: Mapping[str, Any] | None = None,
    presets_path: str | Path | None = None,
) -> tuple[dict[str, Any], str, Path | None]:
    """Resolve and validate a preset by name or inline definition.

    Returns ``(validated_preset_dict, presets_source_label, presets_base_dir)``.
    """
    if presets is not None and presets_path is not None:
        raise PresetValidationError(
            "Specify at most one of 'presets' or 'presets_path', not both."
        )

    if isinstance(preset, Mapping):
        preset_name = preset.get("name", "<inline>")
        if not isinstance(preset_name, str) or not preset_name.strip():
            raise PresetValidationError(
                "Inline preset 'name' must be a non-empty string when provided."
            )
        body = {k: v for k, v in preset.items() if k != "name"}
        validated = validate_preset_definition(preset_name, body)
        base_dir = Path(presets_path).resolve().parent if presets_path is not None else None
        return validated, "<inline>", base_dir

    if not isinstance(preset, str) or not preset.strip():
        raise PresetValidationError(
            f"Preset selector must be a non-empty preset name string or dict, "
            f"got {preset!r}."
        )

    if presets is not None:
        cfg = validate_presets_config(presets)
        source = "<in-memory>"
        base_dir = None
    else:
        resolved_path = (
            Path(presets_path) if presets_path is not None else DEFAULT_PRESETS_PATH
        )
        cfg = load_presets(resolved_path)
        source = str(resolved_path)
        base_dir = resolved_path.resolve().parent

    if preset not in cfg["presets"]:
        available = sorted(cfg["presets"].keys())
        raise PresetValidationError(
            f"Unknown preset '{preset}' in {source}. "
            f"Available presets: {', '.join(available)}."
        )

    return copy.deepcopy(cfg["presets"][preset]), source, base_dir


def _preset_has_mutating_stage(validated_preset: Mapping[str, Any]) -> bool:
    return any(
        entry["stage"] not in READ_ONLY_STAGES
        for entry in validated_preset["stages"]
    )


def _collect_stage_referenced_files(
    validated_preset: Mapping[str, Any],
    *,
    presets_base_dir: Path | None,
) -> list[tuple[str, Path]]:
    """Collect external rule/config/mapping paths referenced by stages for path protection."""
    protected: list[tuple[str, Path]] = []
    for idx, entry in enumerate(validated_preset["stages"]):
        st = entry["stage"]
        opts = entry["options"]
        step = idx + 1
        if st == "lint":
            p = _resolve_option_path(opts.get("config_path"), presets_base_dir=presets_base_dir)
            protected.append((f"step {step} lint config", p or vrm_lint.DEFAULT_CONFIG_PATH))
        elif st == "convert":
            p = _resolve_option_path(opts.get("rules_path"), presets_base_dir=presets_base_dir)
            if p is None:
                p = convert_rules.resolve_rules_path(
                    opts.get("source_shader", "lilToon"),
                    opts.get("target_shader", "MToon"),
                )
            protected.append((f"step {step} convert rules", p))
        elif st == "expressions":
            p = _resolve_option_path(
                opts.get("dictionary_path"), presets_base_dir=presets_base_dir
            )
            protected.append(
                (
                    f"step {step} expression dictionary",
                    convert_expressions.resolve_dictionary_path(p),
                )
            )
        elif st == "expressions-v0":
            dp = _resolve_option_path(
                opts.get("dictionary_path"), presets_base_dir=presets_base_dir
            )
            vp = _resolve_option_path(
                opts.get("v0_mapping_path"), presets_base_dir=presets_base_dir
            )
            protected.append(
                (
                    f"step {step} expression dictionary",
                    convert_expressions.resolve_dictionary_path(dp),
                )
            )
            protected.append(
                (
                    f"step {step} VRM 0.x mapping",
                    convert_expressions_v0.resolve_v0_mapping_path(vp),
                )
            )
        elif st == "expression-fill":
            p = _resolve_option_path(opts.get("rules_path"), presets_base_dir=presets_base_dir)
            protected.append(
                (
                    f"step {step} expression synthesis rules",
                    p or convert_expression_fill.DEFAULT_RULES_PATH,
                )
            )
        elif st == "annotate":
            p = _resolve_option_path(opts.get("config_path"), presets_base_dir=presets_base_dir)
            protected.append(
                (f"step {step} annotate config", p or convert_annotate.DEFAULT_CONFIG_PATH)
            )
        elif st == "springbone":
            p = _resolve_option_path(
                opts.get("presets_path"), presets_base_dir=presets_base_dir
            )
            protected.append(
                (
                    f"step {step} springbone presets",
                    p or convert_springbone.DEFAULT_PRESETS_PATH,
                )
            )
        elif st == "skirt-collider":
            p = _resolve_option_path(opts.get("config_path"), presets_base_dir=presets_base_dir)
            protected.append(
                (
                    f"step {step} skirt-collider config",
                    p or convert_skirt_collider.DEFAULT_CONFIG_PATH,
                )
            )
        elif st == "version":
            p = _resolve_option_path(
                opts.get("mapping_path"), presets_base_dir=presets_base_dir
            )
            protected.append(
                (f"step {step} version mapping", p or convert_version.DEFAULT_MAPPING_PATH)
            )
    return protected


# ---------------------------------------------------------------------------
# Stage Dispatch & Summary Formatting (Delegates Directly to Existing Modules)
# ---------------------------------------------------------------------------


def _format_stage_headline(stage: str, summary: Mapping[str, Any]) -> str:
    """Produce a concise one-line summary string from a stage's own report summary."""
    if stage == "lint":
        return (
            f"status={summary.get('overall_status')}, "
            f"checks={summary.get('total_checks', 0)} "
            f"(ok={summary.get('ok', 0)}, error={summary.get('error', 0)}, "
            f"warning={summary.get('warning', 0)}, info={summary.get('info', 0)})"
        )
    if stage == "verify":
        return (
            f"status={summary.get('overall_status')}, "
            f"checks={summary.get('ok_checks', 0)}/{summary.get('total_checks', 0)} ok, "
            f"refs_checked={summary.get('total_refs_checked', 0)}, "
            f"broken_refs={summary.get('total_broken_refs', 0)}"
        )
    if stage == "convert":
        return (
            f"materials={summary.get('converted_materials', 0)}/"
            f"{summary.get('total_materials', 0)} converted, "
            f"skipped={summary.get('skipped_materials', 0)}, "
            f"changes={summary.get('total_changes', 0)}, "
            f"dropped={summary.get('total_dropped', 0)}, "
            f"unmapped={summary.get('total_unmapped', 0)}"
        )
    if stage == "mtoon":
        return (
            f"materials={summary.get('converted_materials', 0)}/"
            f"{summary.get('total_materials', 0)} converted, "
            f"already_mtoon={summary.get('already_mtoon_materials', 0)}, "
            f"out_of_scope={summary.get('out_of_scope_materials', 0)}"
        )
    if stage == "twist":
        if summary.get("not_applied"):
            return f"not applied: {summary['not_applied']}, model left unchanged"
        return (
            f"chains={summary.get('chains_processed', 0)}, "
            f"bones_added={summary.get('bones_added', 0)} "
            f"(joints {summary.get('joint_count_before', 0)} -> "
            f"{summary.get('joint_count_after', 0)}), "
            f"redistributed_vertices={summary.get('redistributed_vertices', 0)}, "
            f"constraints={summary.get('constraints_emitted', 0)}"
        )
    if stage in ("expressions", "expressions-v0"):
        return (
            f"newly_assigned_presets={summary.get('newly_assigned_preset_count', 0)}, "
            f"preserved={summary.get('preserved_preset_count', 0)}, "
            f"missing={summary.get('missing_preset_count', 0)}, "
            f"morphs_bound={summary.get('newly_assigned_morphs', 0)}/"
            f"{summary.get('total_morphs', 0)}"
        )
    if stage == "expression-fill":
        return (
            f"filled_presets={summary.get('filled_preset_count', 0)}, "
            f"preserved={summary.get('preserved_preset_count', 0)}, "
            f"remaining_missing={summary.get('remaining_missing_preset_count', 0)}, "
            f"synthesized_binds={summary.get('synthesized_bind_count', 0)}"
        )
    if stage == "annotate":
        return (
            f"firstPerson(generated={summary.get('first_person_generated', 0)}, "
            f"existing={summary.get('first_person_existing', 0)}, "
            f"needs_confirmation={summary.get('first_person_needs_confirmation', 0)}), "
            f"colliders(generated={summary.get('colliders_generated', 0)}, "
            f"existing={summary.get('colliders_existing', 0)}, "
            f"skipped={summary.get('colliders_skipped', 0)})"
        )
    if stage == "springbone":
        return (
            f"springs_generated={summary.get('springs_generated', 0)} "
            f"(joints={summary.get('joints_generated', 0)}), "
            f"existing={summary.get('springs_existing_before', 0)}, "
            f"excluded_chains={summary.get('excluded_chains_count', 0)}, "
            f"colliders_preserved={summary.get('colliders_preserved', 0)}"
        )
    if stage == "skirt-collider":
        return (
            f"chains(confirmed={summary.get('confirmed_skirt_chains', 0)}, "
            f"needs_confirmation={summary.get('needs_confirmation_chains', 0)}, "
            f"excluded={summary.get('excluded_chains', 0)}), "
            f"colliders(generated={summary.get('colliders_generated', 0)}, "
            f"existing={summary.get('colliders_existing', 0)}, "
            f"skipped={summary.get('colliders_skipped', 0)})"
        )
    if stage == "version":
        return (
            f"converted={summary.get('converted_count', 0)}, "
            f"kept_unconvertible={summary.get('kept_unconvertible_count', 0)}, "
            f"information_loss={summary.get('information_loss_count', 0)}, "
            f"orientation={summary.get('orientation')}"
        )
    return json.dumps(dict(summary), ensure_ascii=False, sort_keys=True)


def _invoke_stage(
    stage: str,
    stage_input: dict[str, Any],
    options: Mapping[str, Any],
    *,
    presets_base_dir: Path | None,
    last_expressions_report: Mapping[str, Any] | None,
    overrides: Mapping[str, Any] | str | Path | None = None,
    glb_bin: list[bytes | None] | None = None,
) -> tuple[dict[str, Any], dict[str, Any], tuple[str, str] | None]:
    """Call the existing module's public API for a single stage.

    ``glb_bin`` is a one-item list holding the GLB BIN chunk. The ``version``
    stage (turns the model) and the ``twist`` stage (moves skin weights)
    replace the item; no other stage touches it.

    Returns ``(next_gltf, stage_report, soft_failure)`` where ``soft_failure``
    is ``(error_type, reason)`` if a diagnostic stage tripped a configured fail
    condition (``lint`` with ``fail_on_error=True`` or ``verify`` with
    ``fail_on_issue=True``), or ``None`` on success.
    """
    if stage == "lint":
        cfg_path = _resolve_option_path(
            options.get("config_path"), presets_base_dir=presets_base_dir
        )
        report = vrm_lint.lint_gltf(stage_input, config_path=cfg_path)
        soft_failure: tuple[str, str] | None = None
        if options.get("fail_on_error", False):
            err_count = int(report["summary"].get("error", 0))
            if err_count > 0:
                soft_failure = (
                    "LintErrorThresholdExceeded",
                    f"Lint reported {err_count} error-severity issue(s) with fail_on_error=True.",
                )
        return stage_input, report, soft_failure

    if stage == "verify":
        report = vrm_output_verify.verify_gltf(stage_input)
        soft_failure = None
        if options.get("fail_on_issue", True):
            s = report["summary"]
            if not s.get("ok", True):
                soft_failure = (
                    "VerificationFailed",
                    f"Output verification failed: {s.get('issue_checks', 0)} check(s) "
                    f"reported {s.get('total_broken_refs', 0)} broken reference(s).",
                )
        return stage_input, report, soft_failure

    if stage == "convert":
        rules_path = _resolve_option_path(
            options.get("rules_path"), presets_base_dir=presets_base_dir
        )
        if rules_path is None:
            rules_path = convert_rules.resolve_rules_path(
                options.get("source_shader", "lilToon"),
                options.get("target_shader", "MToon"),
            )
        rules = convert_rules.load_rules(rules_path)
        out_gltf, report = convert_apply.apply_rules_to_gltf(stage_input, rules)
        return out_gltf, report, None

    if stage == "mtoon":
        mtoon_opts = convert_mtoon.MToonConversionOptions(**options)
        out_gltf, report = convert_mtoon.convert_gltf_to_mtoon(
            stage_input, options=mtoon_opts
        )
        return out_gltf, report, None

    if stage == "twist":
        kwargs: dict[str, Any] = {}
        if "chains" in options:
            kwargs["chains"] = list(options["chains"])
        if "twist_count" in options:
            kwargs["twist_count"] = options["twist_count"]
        if "skin_index" in options:
            kwargs["skin_index"] = options["skin_index"]
        if "emit_constraints" in options:
            kwargs["emit_constraints"] = options["emit_constraints"]
        if "interpolation" in options:
            kwargs["interpolation"] = options["interpolation"]
        try:
            out_gltf, out_bin, report = convert_twist.generate_twist_bones_with_bin(
                stage_input, glb_bin[0] if glb_bin is not None else None, **kwargs
            )
        except convert_twist.ChainNotFoundError as exc:
            # Twist bones are an optional addition: a model without the target
            # chain goes on unchanged, and the report says why.
            return stage_input, convert_twist.build_not_applied_report(exc), None
        if glb_bin is not None:
            glb_bin[0] = out_bin
        return out_gltf, report, None

    if stage == "expressions":
        dict_path = _resolve_option_path(
            options.get("dictionary_path"), presets_base_dir=presets_base_dir
        )
        dictionary = convert_expressions.load_expression_dictionary(
            convert_expressions.resolve_dictionary_path(dict_path)
        )
        out_gltf, report = convert_expressions.map_expressions(
            stage_input,
            dictionary,
            confidence_threshold=options.get(
                "confidence_threshold",
                convert_expressions.DEFAULT_AUTO_APPLY_THRESHOLD,
            ),
            proposal_threshold=options.get(
                "proposal_threshold",
                convert_expressions.DEFAULT_PROPOSAL_THRESHOLD,
            ),
        )
        return out_gltf, report, None

    if stage == "expressions-v0":
        dict_path = _resolve_option_path(
            options.get("dictionary_path"), presets_base_dir=presets_base_dir
        )
        v0_path = _resolve_option_path(
            options.get("v0_mapping_path"), presets_base_dir=presets_base_dir
        )
        dictionary = convert_expressions.load_expression_dictionary(
            convert_expressions.resolve_dictionary_path(dict_path)
        )
        v0_mapping = convert_expressions_v0.load_v0_preset_mapping(
            convert_expressions_v0.resolve_v0_mapping_path(v0_path)
        )
        out_gltf, report = convert_expressions_v0.map_expressions_v0(
            stage_input,
            dictionary,
            v0_mapping,
            confidence_threshold=options.get(
                "confidence_threshold",
                convert_expressions.DEFAULT_AUTO_APPLY_THRESHOLD,
            ),
            proposal_threshold=options.get(
                "proposal_threshold",
                convert_expressions.DEFAULT_PROPOSAL_THRESHOLD,
            ),
        )
        return out_gltf, report, None

    if stage == "expression-fill":
        rules_path = _resolve_option_path(
            options.get("rules_path"), presets_base_dir=presets_base_dir
        )
        rules = convert_expression_fill.load_synthesis_rules(rules_path)
        target_presets = options.get("target_presets")
        use_prev = options.get("use_previous_mapping_report", True)
        mapping_report = (
            copy.deepcopy(last_expressions_report)
            if (use_prev and target_presets is None and last_expressions_report is not None)
            else None
        )
        out_gltf, report = convert_expression_fill.fill_missing_expressions(
            stage_input,
            rules=rules,
            mapping_report=mapping_report,
            target_presets=target_presets,
        )
        return out_gltf, report, None

    if stage == "annotate":
        cfg_path = _resolve_option_path(
            options.get("config_path"), presets_base_dir=presets_base_dir
        )
        out_gltf, report = convert_annotate.annotate_gltf(
            stage_input,
            config_path=cfg_path,
            generate_first_person=options.get("generate_first_person", True),
            generate_colliders=options.get("generate_colliders", True),
        )
        return out_gltf, report, None

    if stage == "springbone":
        sb_path = _resolve_option_path(
            options.get("presets_path"), presets_base_dir=presets_base_dir
        )
        out_gltf, report = convert_springbone.generate_springbones(
            stage_input,
            presets_path=sb_path,
            categories=options.get("categories"),
            link_existing_collider_groups=options.get("link_existing_collider_groups"),
            overrides=overrides,
        )
        return out_gltf, report, None

    if stage == "skirt-collider":
        cfg_path = _resolve_option_path(
            options.get("config_path"), presets_base_dir=presets_base_dir
        )
        out_gltf, report = convert_skirt_collider.generate_skirt_colliders(
            stage_input,
            config_path=cfg_path,
        )
        return out_gltf, report, None

    if stage == "version":
        map_path = _resolve_option_path(
            options.get("mapping_path"), presets_base_dir=presets_base_dir
        )
        out_gltf, out_bin, report = convert_version.convert_version_with_bin(
            stage_input,
            glb_bin[0] if glb_bin is not None else None,
            options.get("target_version", "auto"),
            mapping_path=map_path,
        )
        if glb_bin is not None:
            glb_bin[0] = out_bin
        return out_gltf, report, None

    raise PresetValidationError(f"Unsupported stage '{stage}'.")


# ---------------------------------------------------------------------------
# Pipeline Execution Core
# ---------------------------------------------------------------------------


def _resolve_springbone_presets_path(
    validated_preset: Mapping[str, Any],
    *,
    presets_base_dir: Path | None,
) -> Path | None:
    """Return the resolved springbone presets path configured in a preset, if any."""
    for entry in validated_preset.get("stages", []):
        if entry.get("stage") == "springbone":
            opts = entry.get("options", {})
            return _resolve_option_path(
                opts.get("presets_path"), presets_base_dir=presets_base_dir
            )
    return None


def _validate_overrides_for_preset(
    overrides: Mapping[str, Any] | str | Path,
    validated_preset: Mapping[str, Any],
    *,
    presets_base_dir: Path | None,
) -> None:
    """Pre-validate user overrides via himorogi_overrides before executing any stage."""
    raw_overrides, _ = himorogi_overrides.resolve_overrides_input(overrides)
    sb_presets_path = _resolve_springbone_presets_path(
        validated_preset, presets_base_dir=presets_base_dir
    )
    himorogi_overrides.validate_overrides(
        raw_overrides,
        springbone_presets_path=sb_presets_path,
    )


def _execute_pipeline(
    gltf: Mapping[str, Any],
    validated_preset: Mapping[str, Any],
    *,
    presets_source: str,
    presets_base_dir: Path | None,
    include_stage_reports: bool = False,
    collect_intermediates: bool = False,
    overrides: Mapping[str, Any] | str | Path | None = None,
    glb_bin: list[bytes | None] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any], list[dict[str, Any]]]:
    """Execute a pre-validated preset over a deep-copied glTF dict."""
    if not isinstance(gltf, Mapping):
        raise PipelineInputError(
            f"Invalid glTF input: expected a JSON object (dict), got {type(gltf).__name__}."
        )

    # Pipeline-level deep copy guarantees caller's dict is never mutated.
    current_gltf: dict[str, Any] = copy.deepcopy(dict(gltf))
    stages_cfg: list[dict[str, Any]] = list(validated_preset["stages"])

    stage_records: list[dict[str, Any]] = []
    intermediates: list[dict[str, Any]] = []
    last_expressions_report: dict[str, Any] | None = None
    overrides_applied_record: dict[str, Any] | None = None

    failed_info: dict[str, Any] | None = None

    for idx, entry in enumerate(stages_cfg):
        step = idx + 1
        stage_name: str = entry["stage"]
        stage_opts: dict[str, Any] = copy.deepcopy(entry["options"])
        kind = "inspect" if stage_name in READ_ONLY_STAGES else "transform"

        if failed_info is not None:
            stage_records.append(
                {
                    "index": idx,
                    "step": step,
                    "stage": stage_name,
                    "kind": kind,
                    "status": "skipped",
                    "options": stage_opts,
                    "summary": None,
                    "headline": (
                        f"Skipped because step {failed_info['step']} "
                        f"('{failed_info['stage']}') failed."
                    ),
                    "error": None,
                }
            )
            continue

        # Always pass a fresh deep copy into each stage.
        stage_input = copy.deepcopy(current_gltf)

        try:
            next_gltf, stage_report, soft_failure = _invoke_stage(
                stage_name,
                stage_input,
                stage_opts,
                presets_base_dir=presets_base_dir,
                last_expressions_report=last_expressions_report,
                overrides=overrides,
                glb_bin=glb_bin,
            )
        except Exception as exc:
            err_type = type(exc).__name__
            err_msg = str(exc)
            failed_info = {
                "index": idx,
                "step": step,
                "stage": stage_name,
                "error_type": err_type,
                "reason": err_msg,
            }
            stage_records.append(
                {
                    "index": idx,
                    "step": step,
                    "stage": stage_name,
                    "kind": kind,
                    "status": "failed",
                    "options": stage_opts,
                    "summary": None,
                    "headline": f"FAILED ({err_type}): {err_msg}",
                    "error": {"type": err_type, "message": err_msg},
                }
            )
            continue

        raw_summary = stage_report.get("summary")
        stage_summary = (
            copy.deepcopy(raw_summary) if isinstance(raw_summary, Mapping) else {}
        )
        headline = _format_stage_headline(stage_name, stage_summary)

        if soft_failure is not None:
            err_type, err_msg = soft_failure
            failed_info = {
                "index": idx,
                "step": step,
                "stage": stage_name,
                "error_type": err_type,
                "reason": err_msg,
            }
            rec: dict[str, Any] = {
                "index": idx,
                "step": step,
                "stage": stage_name,
                "kind": kind,
                "status": "failed",
                "options": stage_opts,
                "summary": stage_summary,
                "headline": f"FAILED ({err_type}): {err_msg} | {headline}",
                "error": {"type": err_type, "message": err_msg},
            }
            if include_stage_reports:
                rec["stage_report"] = copy.deepcopy(stage_report)
            stage_records.append(rec)
            if collect_intermediates:
                intermediates.append(
                    {
                        "step": step,
                        "stage": stage_name,
                        "kind": kind,
                        "status": "failed",
                        "gltf": None,
                        "report": copy.deepcopy(stage_report),
                    }
                )
            continue

        # Stage succeeded.
        if kind == "transform":
            current_gltf = copy.deepcopy(next_gltf)
        if stage_name == "expressions":
            last_expressions_report = copy.deepcopy(stage_report)

        rec = {
            "index": idx,
            "step": step,
            "stage": stage_name,
            "kind": kind,
            "status": "ok",
            "options": stage_opts,
            "summary": stage_summary,
            "headline": headline,
            "error": None,
        }
        if "overrides_applied" in stage_report:
            stage_ovr = copy.deepcopy(stage_report["overrides_applied"])
            rec["overrides_applied"] = stage_ovr
            overrides_applied_record = copy.deepcopy(stage_ovr)
        if include_stage_reports:
            rec["stage_report"] = copy.deepcopy(stage_report)
        stage_records.append(rec)

        if collect_intermediates:
            intermediates.append(
                {
                    "step": step,
                    "stage": stage_name,
                    "kind": kind,
                    "status": "ok",
                    "gltf": copy.deepcopy(current_gltf) if kind == "transform" else None,
                    "report": copy.deepcopy(stage_report),
                }
            )

    succeeded_count = sum(1 for r in stage_records if r["status"] == "ok")
    failed_count = sum(1 for r in stage_records if r["status"] == "failed")
    skipped_count = sum(1 for r in stage_records if r["status"] == "skipped")
    executed_count = succeeded_count + failed_count

    final_gltf: dict[str, Any] | None = (
        copy.deepcopy(current_gltf) if failed_info is None else None
    )
    overall_status = "ok" if failed_info is None else "failed"

    pipeline_report: dict[str, Any] = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "tool": "himorogi_pipeline",
        "preset": validated_preset["name"],
        "preset_description": validated_preset["description"],
        "presets_source": presets_source,
        "status": overall_status,
        "failed_stage": copy.deepcopy(failed_info),
        "summary": {
            "status": overall_status,
            "total_stages": len(stages_cfg),
            "executed_stages": executed_count,
            "succeeded_stages": succeeded_count,
            "failed_stages": failed_count,
            "skipped_stages": skipped_count,
            "failed_stage": failed_info["stage"] if failed_info is not None else None,
            "failed_step": failed_info["step"] if failed_info is not None else None,
            "failure_reason": failed_info["reason"] if failed_info is not None else None,
            "output_produced": final_gltf is not None,
        },
        "stages": stage_records,
    }
    if overrides_applied_record is not None:
        pipeline_report["overrides_applied"] = overrides_applied_record

    return final_gltf, pipeline_report, intermediates


def run_pipeline(
    gltf: Mapping[str, Any],
    preset: str | Mapping[str, Any] = DEFAULT_PRESET_NAME,
    *,
    presets: Mapping[str, Any] | None = None,
    presets_path: str | Path | None = None,
    include_stage_reports: bool = False,
    overrides: Mapping[str, Any] | str | Path | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Run a preset pipeline over an in-memory glTF JSON dict without mutating it.

    Preset validation (stage names, options, and stage order) and overrides
    validation happen strictly BEFORE any stage executes; invalid presets raise
    ``PresetValidationError`` and invalid overrides raise
    ``himorogi_overrides.OverrideError``.

    Returns ``(final_gltf, pipeline_report)`` where ``final_gltf`` is a new
    glTF dict on full success, or ``None`` if any stage failed.
    """
    validated_preset, presets_source, presets_base_dir = resolve_preset(
        preset,
        presets=presets,
        presets_path=presets_path,
    )
    if overrides is not None:
        _validate_overrides_for_preset(
            overrides,
            validated_preset,
            presets_base_dir=presets_base_dir,
        )
    final_gltf, report, _ = _execute_pipeline(
        gltf,
        validated_preset,
        presets_source=presets_source,
        presets_base_dir=presets_base_dir,
        include_stage_reports=include_stage_reports,
        collect_intermediates=False,
        overrides=overrides,
    )
    return final_gltf, report


# ---------------------------------------------------------------------------
# Report Formatting
# ---------------------------------------------------------------------------


def format_pipeline_report_json(
    report: Mapping[str, Any],
    *,
    indent: int = 2,
) -> str:
    """Serialize a pipeline report dict to strict UTF-8 JSON text."""
    valid_indent = _validate_indent(indent)
    return _serialize_json(report, indent=valid_indent, label="pipeline report")


def format_pipeline_report_text(report: Mapping[str, Any]) -> str:
    """Render a human-readable text summary of a pipeline execution report."""
    s = report["summary"]
    lines: list[str] = [
        "Himorogi Pipeline Report",
        "========================",
        f"Preset        : {report.get('preset')}",
        f"Presets Source: {report.get('presets_source')}",
        f"Overall Status: {str(report.get('status', 'unknown')).upper()}",
        (
            f"Stages        : {s.get('succeeded_stages', 0)}/{s.get('total_stages', 0)} succeeded, "
            f"{s.get('failed_stages', 0)} failed, {s.get('skipped_stages', 0)} skipped"
        ),
        f"Output Created: {'yes' if s.get('output_produced') else 'no'}",
    ]
    failed = report.get("failed_stage")
    if isinstance(failed, Mapping):
        lines.append(
            f"Failed Stage  : step {failed.get('step')} '{failed.get('stage')}' "
            f"({failed.get('error_type')}): {failed.get('reason')}"
        )
    ovr = report.get("overrides_applied")
    if isinstance(ovr, Mapping):
        ovr_s = ovr.get("summary", {})
        lines.append(
            f"Overrides     : source={ovr.get('source', '<unknown>')} "
            f"(chain_applied={ovr_s.get('chain_overrides_applied', 0)}, "
            f"chain_excluded={ovr_s.get('chain_overrides_excluded', 0)}, "
            f"presets={ovr_s.get('preset_overrides_count', 0)}, "
            f"clamped={ovr_s.get('clamped_count', 0)})"
        )

    lines.append("")
    lines.append("Stage Details:")
    for st in report.get("stages", []):
        tag = str(st.get("status", "unknown")).upper().ljust(7)
        lines.append(
            f"  [{tag}] step {st.get('step')} ({st.get('stage')}): {st.get('headline', '')}"
        )

    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# File-level Safe Pipeline Execution
# ---------------------------------------------------------------------------


def _validate_file_paths(
    *,
    input_path: Path,
    output_path: Path | None,
    report_path: Path | None,
    text_report_path: Path | None,
    intermediate_dir: Path | None,
    validated_preset: Mapping[str, Any],
    presets_file_path: Path | None,
    presets_base_dir: Path | None,
    overrides_path: Path | None = None,
) -> None:
    """Validate all output/intermediate paths before executing any stage."""
    protected_inputs: list[tuple[str, Path]] = [("input file", input_path)]
    if presets_file_path is not None:
        protected_inputs.append(("presets file", presets_file_path))
    if overrides_path is not None:
        protected_inputs.append(("overrides file", overrides_path))
    protected_inputs.extend(
        _collect_stage_referenced_files(
            validated_preset, presets_base_dir=presets_base_dir
        )
    )

    output_targets: list[tuple[str, Path]] = []
    if output_path is not None:
        output_targets.append(("final output", output_path))
    if report_path is not None:
        output_targets.append(("report", report_path))
    if text_report_path is not None:
        output_targets.append(("text report", text_report_path))

    if intermediate_dir is not None:
        if intermediate_dir.exists() and not intermediate_dir.is_dir():
            raise PipelineInputError(
                f"intermediate_dir '{intermediate_dir}' exists and is not a directory."
            )
        for idx, entry in enumerate(validated_preset["stages"]):
            step = idx + 1
            st = entry["stage"]
            output_targets.append(
                (
                    f"intermediate report (step {step} {st})",
                    intermediate_dir / f"{step:02d}_{st}.report.json",
                )
            )
            if st not in READ_ONLY_STAGES:
                output_targets.append(
                    (
                        f"intermediate glTF (step {step} {st})",
                        intermediate_dir / f"{step:02d}_{st}.gltf.json",
                    )
                )

    seen_outputs: list[tuple[str, Path]] = []
    for out_label, out_path in output_targets:
        if out_path.exists() and out_path.is_dir():
            raise PipelineInputError(
                f"{out_label} path '{out_path}' points to an existing directory."
            )
        for in_label, in_path in protected_inputs:
            if _same_path(out_path, in_path):
                raise PipelineInputError(
                    f"Refusing to overwrite {in_label} '{in_path}': "
                    f"{out_label} path '{out_path}' must be distinct."
                )
        for prev_label, prev_path in seen_outputs:
            if _same_path(out_path, prev_path):
                raise PipelineInputError(
                    f"{out_label} path '{out_path}' collides with "
                    f"{prev_label} path '{prev_path}'."
                )
        seen_outputs.append((out_label, out_path))


def run_pipeline_file(
    input_path: str | Path,
    output_path: str | Path | None,
    *,
    preset: str | Mapping[str, Any] = DEFAULT_PRESET_NAME,
    presets: Mapping[str, Any] | None = None,
    presets_path: str | Path | None = None,
    report_path: str | Path | None = None,
    text_report_path: str | Path | None = None,
    intermediate_dir: str | Path | None = None,
    include_stage_reports: bool = False,
    overrides: Mapping[str, Any] | str | Path | None = None,
    indent: int = 2,
) -> dict[str, Any]:
    """Run a preset pipeline on a glTF JSON file with full non-destructive guarantees.

    - Validates preset, stage order, stage options, and output/intermediate path
      safety BEFORE reading or executing any stage.
    - Never mutates ``input_path``.
    - On middle-stage failure: does NOT create or touch ``output_path``; writes
      ``report_path`` / ``text_report_path`` (and executed intermediate reports)
      so the failure stage and reason are recorded.
    - Returns the pipeline execution report dict.
    """
    valid_indent = _validate_indent(indent)

    # 1. Validate preset & stage order BEFORE doing any work or creating files.
    validated_preset, presets_source, presets_base_dir = resolve_preset(
        preset,
        presets=presets,
        presets_path=presets_path,
    )

    has_mutating = _preset_has_mutating_stage(validated_preset)
    in_p = Path(input_path)
    out_p = Path(output_path) if output_path is not None else None
    rep_p = Path(report_path) if report_path is not None else None
    txt_p = Path(text_report_path) if text_report_path is not None else None
    int_dir = Path(intermediate_dir) if intermediate_dir is not None else None

    if has_mutating and out_p is None:
        raise PipelineInputError(
            f"Preset '{validated_preset['name']}' contains conversion stages and "
            "requires an explicit output_path (must differ from input_path)."
        )

    presets_file_path: Path | None = None
    if not isinstance(preset, Mapping) and presets is None:
        presets_file_path = (
            Path(presets_path) if presets_path is not None else DEFAULT_PRESETS_PATH
        )

    ovr_p = Path(overrides) if isinstance(overrides, (str, Path)) else None

    # 2. Validate all paths and overrides before reading/executing.
    _validate_file_paths(
        input_path=in_p,
        output_path=out_p,
        report_path=rep_p,
        text_report_path=txt_p,
        intermediate_dir=int_dir,
        validated_preset=validated_preset,
        presets_file_path=presets_file_path,
        presets_base_dir=presets_base_dir,
        overrides_path=ovr_p,
    )
    if overrides is not None:
        _validate_overrides_for_preset(
            overrides,
            validated_preset,
            presets_base_dir=presets_base_dir,
        )

    # 3. Load input (read-only): GLB (.vrm / .glb) via glb_io or glTF JSON (.gltf / .json).
    is_glb_input = glb_io.is_glb_path(in_p)
    glb_bin_chunk: bytes | None = None
    glb_unknown_chunks: tuple[dict[str, Any], ...] = ()

    if is_glb_input:
        try:
            glb_doc = glb_io.read_glb_file(in_p)
        except glb_io.GlbError as exc:
            raise PipelineInputError(str(exc)) from exc
        gltf_data: Any = glb_doc.gltf
        glb_bin_chunk = glb_doc.bin_chunk
        glb_unknown_chunks = glb_doc.unknown_chunks
    else:
        gltf_data = _load_json_file(
            in_p, label="input glTF JSON", error_cls=PipelineInputError
        )
        if not isinstance(gltf_data, Mapping):
            raise PipelineInputError(
                f"Invalid input glTF JSON in '{in_p}': root must be a JSON object, "
                f"got {type(gltf_data).__name__}."
            )

    # 4. Execute stages.
    glb_bin = [glb_bin_chunk]
    final_gltf, report, intermediates = _execute_pipeline(
        gltf_data,
        validated_preset,
        presets_source=presets_source,
        presets_base_dir=presets_base_dir,
        include_stage_reports=include_stage_reports,
        collect_intermediates=int_dir is not None,
        overrides=overrides,
        glb_bin=glb_bin,
    )

    output_written = final_gltf is not None and out_p is not None
    report["input_file"] = str(in_p)
    report["output_file"] = str(out_p) if output_written else None
    report["summary"]["output_file_written"] = output_written
    if glb_unknown_chunks:
        report["glb_unknown_chunks"] = [
            dict(chunk) for chunk in glb_unknown_chunks
        ]

    # 5. Prepare serialized payloads in memory before touching disk.
    binary_writes: list[tuple[Path, bytes]] = []
    writes: list[tuple[Path, str]] = []
    if output_written and out_p is not None:
        if is_glb_input:
            try:
                glb_out_bytes = glb_io.build_glb(final_gltf, glb_bin[0])
            except glb_io.GlbError as exc:
                raise PipelineInputError(
                    f"Failed to build output GLB '{out_p}': {exc}"
                ) from exc
            binary_writes.append((out_p, glb_out_bytes))
        else:
            writes.append(
                (
                    out_p,
                    _serialize_json(
                        final_gltf, indent=valid_indent, label="final output glTF"
                    ),
                )
            )

    if int_dir is not None:
        for item in intermediates:
            step = item["step"]
            st = item["stage"]
            if item["report"] is not None:
                rep_target = int_dir / f"{step:02d}_{st}.report.json"
                writes.append(
                    (
                        rep_target,
                        _serialize_json(
                            item["report"],
                            indent=valid_indent,
                            label=f"step {step} ({st}) report",
                        ),
                    )
                )
            if item["gltf"] is not None:
                gltf_target = int_dir / f"{step:02d}_{st}.gltf.json"
                writes.append(
                    (
                        gltf_target,
                        _serialize_json(
                            item["gltf"],
                            indent=valid_indent,
                            label=f"step {step} ({st}) intermediate glTF",
                        ),
                    )
                )

    if rep_p is not None:
        writes.append(
            (
                rep_p,
                format_pipeline_report_json(report, indent=valid_indent),
            )
        )
    if txt_p is not None:
        txt_payload = format_pipeline_report_text(report)
        if glb_unknown_chunks:
            txt_payload = (
                txt_payload
                + "\n"
                + glb_io.format_unknown_chunks_note(glb_unknown_chunks)
            )
        writes.append((txt_p, txt_payload))

    if binary_writes:
        _write_binary_files(binary_writes)
    if writes:
        _write_text_files(writes)
    if glb_unknown_chunks:
        sys.stderr.write(glb_io.format_unknown_chunks_note(glb_unknown_chunks))

    return report


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="himorogi_pipeline",
        description=(
            "Run chained Himorogi glTF/VRM conversion presets defined in an "
            "external JSON file."
        ),
    )
    parser.add_argument(
        "input",
        nargs="?",
        default=None,
        help="Input glTF 2.0 JSON (.gltf/.json) or GLB/VRM (.vrm/.glb) file path.",
    )
    parser.add_argument(
        "-p",
        "--preset",
        default=DEFAULT_PRESET_NAME,
        help=f"Preset name to run (default: {DEFAULT_PRESET_NAME}).",
    )
    parser.add_argument(
        "--presets",
        default=None,
        help=f"External pipeline presets JSON path (default: {DEFAULT_PRESETS_PATH}).",
    )
    parser.add_argument(
        "--overrides",
        default=None,
        help="Optional user overrides JSON file path (schema_version 1).",
    )
    parser.add_argument(
        "-o",
        "--output",
        default=None,
        help=(
            "Final output path (GLB/VRM for .vrm/.glb input, glTF JSON for .gltf/.json input; "
            "required for presets with conversion stages; must differ from input and is NOT "
            "created if any stage fails)."
        ),
    )
    parser.add_argument(
        "-r",
        "--report",
        default=None,
        help="Optional output path for the pipeline execution report JSON.",
    )
    parser.add_argument(
        "--text-report",
        default=None,
        help="Optional output path for a human-readable text execution report.",
    )
    parser.add_argument(
        "--intermediate-dir",
        default=None,
        help=(
            "Optional directory for per-stage intermediate glTF JSON and stage "
            "report JSON files (never overwrites input or final output)."
        ),
    )
    parser.add_argument(
        "--include-stage-reports",
        action="store_true",
        help="Embed full per-stage report objects inside the pipeline JSON report.",
    )
    parser.add_argument(
        "--list-presets",
        action="store_true",
        help="Validate the presets file, list available presets and stage sequences, and exit.",
    )
    parser.add_argument(
        "--validate-only",
        action="store_true",
        help="Validate the presets file and selected preset without running any stage.",
    )
    parser.add_argument(
        "--indent",
        type=int,
        default=2,
        help="JSON indentation spaces (default: 2).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point.

    Returns:
        ``0`` (``EXIT_OK``) on full pipeline success (or ``--list-presets`` /
        ``--validate-only`` validation success),
        ``1`` (``EXIT_STAGE_FAILED``) when a stage fails during execution
        (final output is NOT created; report explains which stage failed and why),
        ``2`` (``EXIT_VALIDATION_ERROR``) on preset/stage-order validation error,
        invalid CLI arguments, path collision, or input JSON/I/O error.
    """
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        if args.list_presets:
            cfg = load_presets(args.presets)
            for pname, pdef in cfg["presets"].items():
                chain = " -> ".join(st["stage"] for st in pdef["stages"])
                desc = pdef.get("description", "")
                print(f"{pname}: {chain}")
                if desc:
                    print(f"  {desc}")
            return EXIT_OK

        if args.validate_only:
            validated, src, base_dir = resolve_preset(
                args.preset, presets_path=args.presets
            )
            if args.overrides is not None:
                _validate_overrides_for_preset(
                    args.overrides, validated, presets_base_dir=base_dir
                )
            chain = " -> ".join(st["stage"] for st in validated["stages"])
            print(f"Preset '{validated['name']}' is valid ({src}): {chain}")
            return EXIT_OK

        if args.input is None:
            raise PipelineInputError(
                "Missing required positional argument: input glTF JSON (.gltf/.json) or GLB/VRM (.vrm/.glb) file path."
            )

        report = run_pipeline_file(
            input_path=args.input,
            output_path=args.output,
            preset=args.preset,
            presets_path=args.presets,
            report_path=args.report,
            text_report_path=args.text_report,
            intermediate_dir=args.intermediate_dir,
            include_stage_reports=args.include_stage_reports,
            overrides=args.overrides,
            indent=args.indent,
        )
    except (PipelineError, himorogi_overrides.OverrideError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return EXIT_VALIDATION_ERROR

    s = report["summary"]
    if report["status"] != "ok":
        failed = report["failed_stage"]
        print(
            f"Pipeline '{report['preset']}' FAILED at step {failed['step']} "
            f"('{failed['stage']}'): [{failed['error_type']}] {failed['reason']} "
            f"({s['succeeded_stages']}/{s['total_stages']} succeeded, "
            f"{s['skipped_stages']} skipped; final output NOT created).",
            file=sys.stderr,
        )
        return EXIT_STAGE_FAILED

    out_note = f" Output: {args.output}" if args.output is not None else ""
    print(
        f"Pipeline '{report['preset']}' complete: "
        f"{s['succeeded_stages']}/{s['total_stages']} stage(s) succeeded.{out_note}"
    )
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
