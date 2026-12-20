"""Fill missing VRM 1.0 expression presets by synthesizing morph target binds.

Takes a glTF JSON dictionary (typically the output of ``convert_expressions.py``
along with its optional mapping report) and an external JSON synthesis rules
file (default: ``rules/expression_synthesis.json``). For missing expression
presets that have an explicit, explainable synthesis rule (such as bilateral
``blink`` from ``blinkLeft`` + ``blinkRight``, or bilateral eye-look presets
from left/right eye morph pairs), generates weighted ``morphTargetBinds``
references to existing morph targets.

Presets that are already assigned are never overwritten. Presets with no
applicable synthesis rule or missing required sources are left missing and
reported honestly. No new morph geometry is created, the input dict is never
mutated, and the input file is never overwritten.

Uses the Python standard library only and performs no network access.
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import re
import sys
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

RULES_SCHEMA_VERSIONS = frozenset({1})
REPORT_SCHEMA_VERSION = 1

DEFAULT_RULES_PATH = (
    Path(__file__).resolve().parent / "rules" / "expression_synthesis.json"
)

STANDARD_VRM1_PRESETS: tuple[str, ...] = (
    "happy",
    "angry",
    "sad",
    "relaxed",
    "surprised",
    "neutral",
    "blink",
    "blinkLeft",
    "blinkRight",
    "lookUp",
    "lookDown",
    "lookLeft",
    "lookRight",
    "aa",
    "ih",
    "ou",
    "ee",
    "oh",
)

VALID_SOURCE_KINDS = frozenset({"presets", "morphs"})
VALID_COMBINE_MODES = frozenset({"sum", "average"})

_VRM_BIND_KEYS = ("morphTargetBinds", "materialColorBinds", "textureTransformBinds")
_SEPARATOR_RE = re.compile(r"[\s_\-./:()\[\]]+")
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_WEIGHT_EPSILON = 1e-9
_WEIGHT_ROUND_DIGITS = 6


class ExpressionSynthesisRulesError(ValueError):
    """Raised when a synthesis rules JSON file cannot be loaded or validated."""


class ExpressionFillError(ValueError):
    """Raised when glTF input, mapping report, or CLI arguments fail validation."""


@dataclass(frozen=True)
class PresetSourceSpec:
    """Source specification referencing an already-assigned VRM 1.0 preset."""

    role: str
    preset: str
    weight: float = 1.0


@dataclass(frozen=True)
class MorphSourceSpec:
    """Source specification matching an existing morph target by name patterns."""

    role: str
    weight: float
    exact: tuple[str, ...]
    partial: tuple[str, ...] = ()
    exclude_substrings: tuple[str, ...] = ()
    exclude_tokens: tuple[str, ...] = ()


@dataclass(frozen=True)
class SynthesisRule:
    """Single validated synthesis rule for filling one missing VRM 1.0 preset."""

    rule_id: str
    target_preset: str
    priority: int
    source_kind: str
    combine_mode: str
    require_distinct_morphs: bool
    require_same_node: bool
    sources: tuple[PresetSourceSpec, ...] | tuple[MorphSourceSpec, ...]
    rationale: str


@dataclass(frozen=True)
class SynthesisRuleSet:
    """Validated collection of external expression synthesis rules."""

    schema_version: int
    target_spec: str
    spec_version: str
    target_presets: tuple[str, ...]
    rules: tuple[SynthesisRule, ...]
    description: str | None = None
    source_path: str | None = None


@dataclass(frozen=True)
class MorphTargetRef:
    """Reference to a morph target discovered in a glTF JSON structure."""

    node_index: int | None
    node_name: str | None
    mesh_index: int
    mesh_name: str | None
    target_index: int
    morph_name: str


@dataclass(frozen=True)
class _MorphMatch:
    """Internal representation of a morph matching a MorphSourceSpec."""

    ref: MorphTargetRef
    match_type: str  # "exact" or "partial"
    matched_pattern: str
    pattern_index: int


def _is_valid_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _normalize(text: str) -> str:
    """Apply Unicode NFKC normalization, trim whitespace, and lowercase."""
    return unicodedata.normalize("NFKC", text).strip().lower()


def _katakana_to_hiragana(text: str) -> str:
    """Convert standard katakana characters (ァ..ヶ) to hiragana (ぁ..ゖ)."""
    chars: list[str] = []
    for ch in text:
        code = ord(ch)
        if 0x30A1 <= code <= 0x30F6:
            chars.append(chr(code - 0x60))
        else:
            chars.append(ch)
    return "".join(chars)


def _compact(text: str) -> str:
    """Normalize text and remove common separator characters."""
    return _SEPARATOR_RE.sub("", _normalize(text))


def _tokenize(text: str) -> tuple[str, ...]:
    """Split text into normalized tokens on separators and camelCase boundaries."""
    nfkc = unicodedata.normalize("NFKC", text).strip()
    split_camel = _CAMEL_BOUNDARY_RE.sub(" ", nfkc)
    raw_tokens = _SEPARATOR_RE.split(split_camel.lower())
    return tuple(tok for tok in raw_tokens if tok)


def _validate_non_empty_string_list(
    value: Any,
    field_name: str,
    context: str,
    *,
    allow_duplicates: bool = True,
) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ExpressionSynthesisRulesError(
            f"{context}: '{field_name}' must be a list of strings."
        )
    out: list[str] = []
    seen: set[str] = set()
    for idx, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            raise ExpressionSynthesisRulesError(
                f"{context}: '{field_name}[{idx}]' must be a non-empty string."
            )
        if not allow_duplicates:
            if item in seen:
                raise ExpressionSynthesisRulesError(
                    f"{context}: duplicate entry '{item}' in '{field_name}'."
                )
            seen.add(item)
        out.append(item)
    return tuple(out)


def parse_synthesis_rules(
    data: Any,
    *,
    source_path: str | None = None,
) -> SynthesisRuleSet:
    """Validate a parsed JSON structure as a ``SynthesisRuleSet``."""
    if not isinstance(data, Mapping):
        raise ExpressionSynthesisRulesError(
            f"Synthesis rules root must be a JSON object (dict), got {type(data).__name__}."
        )

    schema_version = data.get("schema_version")
    if not _is_valid_int(schema_version) or schema_version not in RULES_SCHEMA_VERSIONS:
        raise ExpressionSynthesisRulesError(
            f"Unsupported synthesis rules schema_version: {schema_version!r} "
            f"(supported: {sorted(RULES_SCHEMA_VERSIONS)})."
        )

    target_spec = data.get("target_spec")
    if not isinstance(target_spec, str) or not target_spec.strip():
        raise ExpressionSynthesisRulesError(
            "Synthesis rules 'target_spec' must be a non-empty string."
        )

    spec_version = data.get("spec_version")
    if not isinstance(spec_version, str) or not spec_version.strip():
        raise ExpressionSynthesisRulesError(
            "Synthesis rules 'spec_version' must be a non-empty string."
        )

    description = data.get("description")
    if description is not None and not isinstance(description, str):
        raise ExpressionSynthesisRulesError(
            "Synthesis rules 'description' must be a string or null."
        )

    if "target_presets" in data and data["target_presets"] is not None:
        target_presets = _validate_non_empty_string_list(
            data["target_presets"],
            "target_presets",
            "Synthesis rules",
            allow_duplicates=False,
        )
        if not target_presets:
            raise ExpressionSynthesisRulesError(
                "Synthesis rules 'target_presets' must not be empty when provided."
            )
    else:
        target_presets = STANDARD_VRM1_PRESETS

    raw_rules = data.get("rules")
    if not isinstance(raw_rules, list):
        raise ExpressionSynthesisRulesError(
            "Synthesis rules 'rules' must be a list of rule objects."
        )

    parsed_rules: list[SynthesisRule] = []
    seen_rule_ids: set[str] = set()

    for idx, raw_rule in enumerate(raw_rules):
        ctx = f"Rule[{idx}]"
        if not isinstance(raw_rule, Mapping):
            raise ExpressionSynthesisRulesError(f"{ctx} must be a JSON object (dict).")

        rule_id = raw_rule.get("id")
        if not isinstance(rule_id, str) or not rule_id.strip():
            raise ExpressionSynthesisRulesError(
                f"{ctx}: 'id' must be a non-empty string."
            )
        if rule_id in seen_rule_ids:
            raise ExpressionSynthesisRulesError(
                f"Duplicate synthesis rule id: '{rule_id}'."
            )
        seen_rule_ids.add(rule_id)
        ctx = f"Rule '{rule_id}'"

        target_preset = raw_rule.get("target_preset")
        if not isinstance(target_preset, str) or not target_preset.strip():
            raise ExpressionSynthesisRulesError(
                f"{ctx}: 'target_preset' must be a non-empty string."
            )

        priority = raw_rule.get("priority", 0)
        if not _is_valid_int(priority):
            raise ExpressionSynthesisRulesError(
                f"{ctx}: 'priority' must be an integer."
            )

        source_kind = raw_rule.get("source_kind")
        if not isinstance(source_kind, str) or source_kind not in VALID_SOURCE_KINDS:
            raise ExpressionSynthesisRulesError(
                f"{ctx}: 'source_kind' must be one of {sorted(VALID_SOURCE_KINDS)}, "
                f"got {source_kind!r}."
            )

        combine_mode = raw_rule.get("combine_mode")
        if not isinstance(combine_mode, str) or combine_mode not in VALID_COMBINE_MODES:
            raise ExpressionSynthesisRulesError(
                f"{ctx}: 'combine_mode' must be one of {sorted(VALID_COMBINE_MODES)}, "
                f"got {combine_mode!r}."
            )

        require_distinct = raw_rule.get("require_distinct_morphs", True)
        if not isinstance(require_distinct, bool):
            raise ExpressionSynthesisRulesError(
                f"{ctx}: 'require_distinct_morphs' must be a boolean."
            )

        require_same_node = raw_rule.get("require_same_node", True)
        if not isinstance(require_same_node, bool):
            raise ExpressionSynthesisRulesError(
                f"{ctx}: 'require_same_node' must be a boolean."
            )

        rationale = raw_rule.get("rationale")
        if not isinstance(rationale, str) or not rationale.strip():
            raise ExpressionSynthesisRulesError(
                f"{ctx}: 'rationale' must be a non-empty string."
            )

        raw_sources = raw_rule.get("sources")
        if not isinstance(raw_sources, list) or len(raw_sources) == 0:
            raise ExpressionSynthesisRulesError(
                f"{ctx}: 'sources' must be a non-empty list."
            )

        seen_roles: set[str] = set()
        if source_kind == "presets":
            preset_sources: list[PresetSourceSpec] = []
            seen_source_presets: set[str] = set()
            for s_idx, src in enumerate(raw_sources):
                s_ctx = f"{ctx}.sources[{s_idx}]"
                if not isinstance(src, Mapping):
                    raise ExpressionSynthesisRulesError(
                        f"{s_ctx} must be a JSON object (dict)."
                    )
                role = src.get("role")
                if not isinstance(role, str) or not role.strip():
                    raise ExpressionSynthesisRulesError(
                        f"{s_ctx}: 'role' must be a non-empty string."
                    )
                if role in seen_roles:
                    raise ExpressionSynthesisRulesError(
                        f"{ctx}: duplicate source role '{role}'."
                    )
                seen_roles.add(role)

                src_preset = src.get("preset")
                if not isinstance(src_preset, str) or not src_preset.strip():
                    raise ExpressionSynthesisRulesError(
                        f"{s_ctx}: 'preset' must be a non-empty string."
                    )
                if src_preset == target_preset:
                    raise ExpressionSynthesisRulesError(
                        f"{s_ctx}: source preset '{src_preset}' cannot equal target_preset."
                    )
                if src_preset in seen_source_presets:
                    raise ExpressionSynthesisRulesError(
                        f"{ctx}: duplicate source preset '{src_preset}'."
                    )
                seen_source_presets.add(src_preset)

                weight = src.get("weight", 1.0)
                if not _is_finite_number(weight) or float(weight) <= 0.0:
                    raise ExpressionSynthesisRulesError(
                        f"{s_ctx}: 'weight' must be a finite number > 0.0, got {weight!r}."
                    )

                preset_sources.append(
                    PresetSourceSpec(
                        role=role,
                        preset=src_preset,
                        weight=float(weight),
                    )
                )
            sources_tuple: tuple[PresetSourceSpec, ...] | tuple[MorphSourceSpec, ...] = tuple(
                preset_sources
            )
        else:
            morph_sources: list[MorphSourceSpec] = []
            for s_idx, src in enumerate(raw_sources):
                s_ctx = f"{ctx}.sources[{s_idx}]"
                if not isinstance(src, Mapping):
                    raise ExpressionSynthesisRulesError(
                        f"{s_ctx} must be a JSON object (dict)."
                    )
                role = src.get("role")
                if not isinstance(role, str) or not role.strip():
                    raise ExpressionSynthesisRulesError(
                        f"{s_ctx}: 'role' must be a non-empty string."
                    )
                if role in seen_roles:
                    raise ExpressionSynthesisRulesError(
                        f"{ctx}: duplicate source role '{role}'."
                    )
                seen_roles.add(role)

                weight = src.get("weight", 1.0)
                if not _is_finite_number(weight) or float(weight) <= 0.0:
                    raise ExpressionSynthesisRulesError(
                        f"{s_ctx}: 'weight' must be a finite number > 0.0, got {weight!r}."
                    )

                exact = _validate_non_empty_string_list(
                    src.get("exact", []), "exact", s_ctx
                )
                partial = _validate_non_empty_string_list(
                    src.get("partial", []), "partial", s_ctx
                )
                if not exact and not partial:
                    raise ExpressionSynthesisRulesError(
                        f"{s_ctx}: must define at least one pattern in 'exact' or 'partial'."
                    )
                exclude_substrings = _validate_non_empty_string_list(
                    src.get("exclude_substrings", []), "exclude_substrings", s_ctx
                )
                exclude_tokens = _validate_non_empty_string_list(
                    src.get("exclude_tokens", []), "exclude_tokens", s_ctx
                )

                morph_sources.append(
                    MorphSourceSpec(
                        role=role,
                        weight=float(weight),
                        exact=exact,
                        partial=partial,
                        exclude_substrings=exclude_substrings,
                        exclude_tokens=exclude_tokens,
                    )
                )
            sources_tuple = tuple(morph_sources)

        parsed_rules.append(
            SynthesisRule(
                rule_id=rule_id,
                target_preset=target_preset,
                priority=priority,
                source_kind=source_kind,
                combine_mode=combine_mode,
                require_distinct_morphs=require_distinct,
                require_same_node=require_same_node,
                sources=sources_tuple,
                rationale=rationale,
            )
        )

    return SynthesisRuleSet(
        schema_version=schema_version,
        target_spec=target_spec,
        spec_version=spec_version,
        target_presets=target_presets,
        rules=tuple(parsed_rules),
        description=description,
        source_path=source_path,
    )


def load_synthesis_rules(path: str | Path | None = None) -> SynthesisRuleSet:
    """Load and validate an external expression synthesis rules JSON file."""
    rules_path = Path(path) if path is not None else DEFAULT_RULES_PATH
    if not rules_path.is_file():
        raise ExpressionSynthesisRulesError(
            f"Synthesis rules file not found: '{rules_path}'."
        )
    try:
        raw_text = rules_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ExpressionSynthesisRulesError(
            f"Failed to read synthesis rules file '{rules_path}': {exc}"
        ) from exc

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ExpressionSynthesisRulesError(
            f"Invalid JSON in synthesis rules file '{rules_path}': {exc}"
        ) from exc

    return parse_synthesis_rules(data, source_path=str(rules_path))


def _extract_mesh_target_names(mesh: Mapping[str, Any]) -> list[str]:
    """Return morph target names from mesh.extras.targetNames (or primitive fallback)."""
    extras = mesh.get("extras")
    if isinstance(extras, Mapping):
        tn = extras.get("targetNames")
        if isinstance(tn, list):
            return [str(s) for s in tn]

    primitives = mesh.get("primitives")
    if isinstance(primitives, list):
        for prim in primitives:
            if isinstance(prim, Mapping):
                p_extras = prim.get("extras")
                if isinstance(p_extras, Mapping):
                    tn = p_extras.get("targetNames")
                    if isinstance(tn, list) and all(isinstance(s, str) for s in tn):
                        return list(tn)
    return []


def _get_mesh_target_count(mesh: Mapping[str, Any]) -> int | None:
    """Return known morph target count for a mesh, or None if not declared."""
    target_names = _extract_mesh_target_names(mesh)
    if target_names:
        return len(target_names)
    primitives = mesh.get("primitives")
    if isinstance(primitives, list):
        for prim in primitives:
            if isinstance(prim, Mapping):
                targets = prim.get("targets")
                if isinstance(targets, list):
                    return len(targets)
    return None


def validate_gltf(gltf: Any) -> None:
    """Validate that ``gltf`` has a valid glTF JSON structure for expression fill."""
    if not isinstance(gltf, Mapping):
        raise ExpressionFillError(
            f"glTF root must be a JSON object (dict), got {type(gltf).__name__}."
        )

    if "meshes" not in gltf:
        raise ExpressionFillError(
            "Invalid glTF input: required top-level key 'meshes' is missing."
        )

    meshes = gltf["meshes"]
    if not isinstance(meshes, list):
        raise ExpressionFillError(
            f"Invalid glTF input: 'meshes' must be a list, got {type(meshes).__name__}."
        )

    for idx, mesh in enumerate(meshes):
        if not isinstance(mesh, Mapping):
            raise ExpressionFillError(
                f"Invalid glTF input: meshes[{idx}] must be an object (dict)."
            )
        if "name" in mesh and mesh["name"] is not None and not isinstance(mesh["name"], str):
            raise ExpressionFillError(
                f"Invalid glTF input: meshes[{idx}].name must be a string."
            )
        extras = mesh.get("extras")
        if extras is not None:
            if not isinstance(extras, Mapping):
                raise ExpressionFillError(
                    f"Invalid glTF input: meshes[{idx}].extras must be an object."
                )
            if "targetNames" in extras and extras["targetNames"] is not None:
                tn = extras["targetNames"]
                if not isinstance(tn, list) or not all(isinstance(s, str) for s in tn):
                    raise ExpressionFillError(
                        f"Invalid glTF input: meshes[{idx}].extras.targetNames "
                        "must be a list of strings."
                    )
        primitives = mesh.get("primitives")
        if primitives is not None:
            if not isinstance(primitives, list):
                raise ExpressionFillError(
                    f"Invalid glTF input: meshes[{idx}].primitives must be a list."
                )
            for p_idx, prim in enumerate(primitives):
                if not isinstance(prim, Mapping):
                    raise ExpressionFillError(
                        f"Invalid glTF input: meshes[{idx}].primitives[{p_idx}] "
                        "must be an object."
                    )
                p_extras = prim.get("extras")
                if p_extras is not None:
                    if not isinstance(p_extras, Mapping):
                        raise ExpressionFillError(
                            f"Invalid glTF input: meshes[{idx}].primitives[{p_idx}].extras "
                            "must be an object."
                        )
                    if "targetNames" in p_extras and p_extras["targetNames"] is not None:
                        p_tn = p_extras["targetNames"]
                        if not isinstance(p_tn, list) or not all(
                            isinstance(s, str) for s in p_tn
                        ):
                            raise ExpressionFillError(
                                f"Invalid glTF input: meshes[{idx}].primitives[{p_idx}]"
                                ".extras.targetNames must be a list of strings."
                            )

    nodes: list[Mapping[str, Any]] = []
    if "nodes" in gltf and gltf["nodes"] is not None:
        raw_nodes = gltf["nodes"]
        if not isinstance(raw_nodes, list):
            raise ExpressionFillError(
                f"Invalid glTF input: 'nodes' must be a list, got {type(raw_nodes).__name__}."
            )
        for idx, node in enumerate(raw_nodes):
            if not isinstance(node, Mapping):
                raise ExpressionFillError(
                    f"Invalid glTF input: nodes[{idx}] must be an object (dict)."
                )
            if "name" in node and node["name"] is not None and not isinstance(node["name"], str):
                raise ExpressionFillError(
                    f"Invalid glTF input: nodes[{idx}].name must be a string."
                )
            if "mesh" in node and node["mesh"] is not None:
                mesh_idx = node["mesh"]
                if not _is_valid_int(mesh_idx) or mesh_idx < 0 or mesh_idx >= len(meshes):
                    raise ExpressionFillError(
                        f"Invalid glTF input: nodes[{idx}].mesh ({mesh_idx!r}) "
                        f"is out of range for {len(meshes)} mesh(es)."
                    )
        nodes = raw_nodes

    for ext_list_key in ("extensionsUsed", "extensionsRequired"):
        if ext_list_key in gltf and gltf[ext_list_key] is not None:
            ext_list = gltf[ext_list_key]
            if not isinstance(ext_list, list) or not all(
                isinstance(item, str) for item in ext_list
            ):
                raise ExpressionFillError(
                    f"Invalid glTF input: '{ext_list_key}' must be a list of strings."
                )

    extensions = gltf.get("extensions")
    if extensions is not None:
        if not isinstance(extensions, Mapping):
            raise ExpressionFillError(
                "Invalid glTF input: 'extensions' must be an object (dict)."
            )
        vrm = extensions.get("VRMC_vrm")
        if vrm is not None:
            if not isinstance(vrm, Mapping):
                raise ExpressionFillError(
                    "Invalid glTF input: 'extensions.VRMC_vrm' must be an object."
                )
            expressions = vrm.get("expressions")
            if expressions is not None:
                if not isinstance(expressions, Mapping):
                    raise ExpressionFillError(
                        "Invalid glTF input: 'extensions.VRMC_vrm.expressions' "
                        "must be an object."
                    )
                preset = expressions.get("preset")
                if preset is not None:
                    if not isinstance(preset, Mapping):
                        raise ExpressionFillError(
                            "Invalid glTF input: 'extensions.VRMC_vrm.expressions.preset' "
                            "must be an object."
                        )
                    for preset_name, preset_obj in preset.items():
                        if not isinstance(preset_obj, Mapping):
                            raise ExpressionFillError(
                                f"Invalid glTF input: preset '{preset_name}' must be an object."
                            )
                        for bind_key in ("materialColorBinds", "textureTransformBinds"):
                            b_val = preset_obj.get(bind_key)
                            if b_val is not None and not isinstance(b_val, list):
                                raise ExpressionFillError(
                                    f"Invalid glTF input: preset '{preset_name}'.{bind_key} "
                                    "must be a list."
                                )
                        morph_binds = preset_obj.get("morphTargetBinds")
                        if morph_binds is not None:
                            if not isinstance(morph_binds, list):
                                raise ExpressionFillError(
                                    f"Invalid glTF input: preset '{preset_name}'.morphTargetBinds "
                                    "must be a list."
                                )
                            for b_idx, bind in enumerate(morph_binds):
                                b_ctx = (
                                    f"Invalid glTF input: preset '{preset_name}'"
                                    f".morphTargetBinds[{b_idx}]"
                                )
                                if not isinstance(bind, Mapping):
                                    raise ExpressionFillError(
                                        f"{b_ctx} must be an object (dict)."
                                    )
                                node_idx = bind.get("node")
                                if (
                                    not _is_valid_int(node_idx)
                                    or node_idx < 0
                                    or node_idx >= len(nodes)
                                ):
                                    raise ExpressionFillError(
                                        f"{b_ctx}.node ({node_idx!r}) is out of range "
                                        f"for {len(nodes)} node(s)."
                                    )
                                node_mesh_idx = nodes[node_idx].get("mesh")
                                if not _is_valid_int(node_mesh_idx):
                                    raise ExpressionFillError(
                                        f"{b_ctx}.node ({node_idx}) does not reference a mesh."
                                    )
                                target_idx = bind.get("index")
                                if not _is_valid_int(target_idx) or target_idx < 0:
                                    raise ExpressionFillError(
                                        f"{b_ctx}.index ({target_idx!r}) must be an integer >= 0."
                                    )
                                target_count = _get_mesh_target_count(meshes[node_mesh_idx])
                                if target_count is not None and target_idx >= target_count:
                                    raise ExpressionFillError(
                                        f"{b_ctx}.index ({target_idx}) is out of range "
                                        f"for mesh[{node_mesh_idx}] with {target_count} target(s)."
                                    )
                                weight = bind.get("weight")
                                if not _is_finite_number(weight) or not (
                                    0.0 <= float(weight) <= 1.0
                                ):
                                    raise ExpressionFillError(
                                        f"{b_ctx}.weight ({weight!r}) must be a finite "
                                        "number in [0.0, 1.0]."
                                    )


def _validate_mapping_report(mapping_report: Any) -> list[str]:
    """Validate a mapping report from ``convert_expressions.py`` and return missing_presets."""
    if not isinstance(mapping_report, Mapping):
        raise ExpressionFillError(
            f"mapping_report must be a JSON object (dict), got {type(mapping_report).__name__}."
        )
    if "missing_presets" not in mapping_report:
        raise ExpressionFillError(
            "Invalid mapping_report: required key 'missing_presets' is missing."
        )
    raw_missing = mapping_report["missing_presets"]
    if not isinstance(raw_missing, list):
        raise ExpressionFillError(
            "Invalid mapping_report: 'missing_presets' must be a list of strings."
        )
    deduped: list[str] = []
    seen: set[str] = set()
    for idx, item in enumerate(raw_missing):
        if not isinstance(item, str) or not item.strip():
            raise ExpressionFillError(
                f"Invalid mapping_report: missing_presets[{idx}] must be a non-empty string."
            )
        if item not in seen:
            seen.add(item)
            deduped.append(item)
    return deduped


def extract_morph_targets(gltf: Mapping[str, Any]) -> list[MorphTargetRef]:
    """Extract all morph target references from a validated glTF dict."""
    meshes: list[Mapping[str, Any]] = list(gltf.get("meshes", []))
    nodes: list[Mapping[str, Any]] = list(gltf.get("nodes") or [])

    mesh_to_nodes: dict[int, list[tuple[int, str | None]]] = {}
    for node_idx, node in enumerate(nodes):
        mesh_idx = node.get("mesh")
        if _is_valid_int(mesh_idx):
            node_name = node.get("name")
            mesh_to_nodes.setdefault(mesh_idx, []).append(
                (node_idx, node_name if isinstance(node_name, str) else None)
            )

    refs: list[MorphTargetRef] = []
    for mesh_idx, mesh in enumerate(meshes):
        target_names = _extract_mesh_target_names(mesh)
        if not target_names:
            continue
        mesh_name = mesh.get("name")
        mesh_name_str = mesh_name if isinstance(mesh_name, str) else None
        referencing_nodes = mesh_to_nodes.get(mesh_idx, [])
        if referencing_nodes:
            for node_idx, node_name in referencing_nodes:
                for target_idx, morph_name in enumerate(target_names):
                    refs.append(
                        MorphTargetRef(
                            node_index=node_idx,
                            node_name=node_name,
                            mesh_index=mesh_idx,
                            mesh_name=mesh_name_str,
                            target_index=target_idx,
                            morph_name=morph_name,
                        )
                    )
        else:
            for target_idx, morph_name in enumerate(target_names):
                refs.append(
                    MorphTargetRef(
                        node_index=None,
                        node_name=None,
                        mesh_index=mesh_idx,
                        mesh_name=mesh_name_str,
                        target_index=target_idx,
                        morph_name=morph_name,
                    )
                )

    return refs


def _is_preset_already_assigned(preset_obj: Any) -> bool:
    """Return True if a VRM 1.0 preset entry already carries at least one bind."""
    if not isinstance(preset_obj, Mapping):
        return False
    for key in _VRM_BIND_KEYS:
        binds = preset_obj.get(key)
        if isinstance(binds, list) and len(binds) > 0:
            return True
    return False


def _is_morph_excluded(
    morph_norm: str,
    morph_kana: str,
    morph_tokens: tuple[str, ...],
    source: MorphSourceSpec,
) -> bool:
    for tok in source.exclude_tokens:
        if _normalize(tok) in morph_tokens:
            return True
    for sub in source.exclude_substrings:
        s_norm = _normalize(sub)
        s_kana = _katakana_to_hiragana(s_norm)
        if s_norm in morph_norm or s_kana in morph_kana:
            return True
    return False


def _match_morph_against_source(
    ref: MorphTargetRef,
    source: MorphSourceSpec,
) -> _MorphMatch | None:
    """Return a match record if ``ref.morph_name`` matches ``source``, else None."""
    morph_norm = _normalize(ref.morph_name)
    if not morph_norm:
        return None
    morph_kana = _katakana_to_hiragana(morph_norm)
    morph_compact = _compact(ref.morph_name)
    morph_tokens = _tokenize(ref.morph_name)

    if _is_morph_excluded(morph_norm, morph_kana, morph_tokens, source):
        return None

    for pat_idx, pat in enumerate(source.exact):
        pat_norm = _normalize(pat)
        pat_kana = _katakana_to_hiragana(pat_norm)
        pat_compact = _compact(pat)
        if (
            morph_norm == pat_norm
            or morph_kana == pat_kana
            or (pat_compact and morph_compact == pat_compact)
        ):
            return _MorphMatch(
                ref=ref,
                match_type="exact",
                matched_pattern=pat,
                pattern_index=pat_idx,
            )

    best_partial: _MorphMatch | None = None
    best_partial_len = -1
    for pat_idx, pat in enumerate(source.partial):
        pat_norm = _normalize(pat)
        pat_kana = _katakana_to_hiragana(pat_norm)
        if pat_norm and (pat_norm in morph_norm or pat_kana in morph_kana):
            if len(pat_norm) > best_partial_len:
                best_partial_len = len(pat_norm)
                best_partial = _MorphMatch(
                    ref=ref,
                    match_type="partial",
                    matched_pattern=pat,
                    pattern_index=pat_idx,
                )

    return best_partial


def _morph_match_sort_key(match: _MorphMatch) -> tuple[int, int, int, int, int]:
    tier = 0 if match.match_type == "exact" else 1
    node_val = match.ref.node_index if match.ref.node_index is not None else 10**9
    return (
        tier,
        -len(_normalize(match.matched_pattern)),
        match.pattern_index,
        node_val,
        match.ref.target_index,
    )


def _compute_effective_scales(
    combine_mode: str,
    weights: Sequence[float],
) -> list[float]:
    if combine_mode == "sum":
        return [float(w) for w in weights]
    total = sum(float(w) for w in weights)
    return [float(w) / total for w in weights]


def _clamp_weight(value: float) -> tuple[float, bool]:
    if value > 1.0:
        return 1.0, True
    if value < 0.0:
        return 0.0, True
    return round(value, _WEIGHT_ROUND_DIGITS), False


def _evaluate_preset_rule(
    rule: SynthesisRule,
    preserved_preset_names: set[str],
    existing_preset_morph_binds: Mapping[str, list[dict[str, Any]]],
    morph_ref_by_key: Mapping[tuple[int, int], MorphTargetRef],
    nodes: Sequence[Mapping[str, Any]],
    meshes: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None, dict[str, Any] | None]:
    """Evaluate a ``source_kind == 'presets'`` rule.

    Returns ``(binds, basis_dict, None)`` on success, or
    ``(None, None, failure_attempt_dict)`` on failure.
    """
    sources = rule.sources
    missing_sources: list[str] = []
    non_morph_sources: list[str] = []
    zero_weight_sources: list[str] = []

    resolved_source_binds: list[tuple[PresetSourceSpec, list[dict[str, Any]]]] = []
    for src in sources:
        assert isinstance(src, PresetSourceSpec)
        if src.preset not in preserved_preset_names:
            missing_sources.append(src.preset)
            continue
        raw_binds = existing_preset_morph_binds.get(src.preset)
        if not raw_binds:
            non_morph_sources.append(src.preset)
            continue
        positive_binds = [
            b for b in raw_binds if float(b["weight"]) > _WEIGHT_EPSILON
        ]
        if not positive_binds:
            zero_weight_sources.append(src.preset)
            continue
        resolved_source_binds.append((src, positive_binds))

    if missing_sources or non_morph_sources or zero_weight_sources:
        if non_morph_sources and not missing_sources:
            reason = "source_has_no_morph_binds"
        elif zero_weight_sources and not missing_sources and not non_morph_sources:
            reason = "zero_weight_source"
        else:
            reason = "missing_required_sources"
        attempt: dict[str, Any] = {
            "rule_id": rule.rule_id,
            "source_kind": rule.source_kind,
            "reason": reason,
            "missing_sources": missing_sources,
        }
        if non_morph_sources:
            attempt["non_morph_sources"] = non_morph_sources
        if zero_weight_sources:
            attempt["zero_weight_sources"] = zero_weight_sources
        return None, None, attempt

    if rule.require_distinct_morphs:
        seen_morphs: dict[tuple[int, int], str] = {}
        conflicts: list[dict[str, Any]] = []
        for src, binds in resolved_source_binds:
            local_keys = {(int(b["node"]), int(b["index"])) for b in binds}
            for key in sorted(local_keys):
                if key in seen_morphs:
                    conflicts.append(
                        {
                            "node": key[0],
                            "index": key[1],
                            "roles": [seen_morphs[key], src.role],
                        }
                    )
                else:
                    seen_morphs[key] = src.role
        if conflicts:
            return (
                None,
                None,
                {
                    "rule_id": rule.rule_id,
                    "source_kind": rule.source_kind,
                    "reason": "shared_morph_conflict",
                    "conflicts": conflicts,
                },
            )

    scales = _compute_effective_scales(
        rule.combine_mode,
        [src.weight for src, _ in resolved_source_binds],
    )

    combined_raw: dict[tuple[int, int], float] = {}
    basis_sources: list[dict[str, Any]] = []

    for (src, binds), scale in zip(resolved_source_binds, scales):
        src_bind_details: list[dict[str, Any]] = []
        for b in binds:
            node_idx = int(b["node"])
            target_idx = int(b["index"])
            src_weight = float(b["weight"])
            contrib = src_weight * scale
            combined_raw[(node_idx, target_idx)] = (
                combined_raw.get((node_idx, target_idx), 0.0) + contrib
            )

            ref = morph_ref_by_key.get((node_idx, target_idx))
            node_name = ref.node_name if ref is not None else nodes[node_idx].get("name")
            mesh_idx = (
                ref.mesh_index
                if ref is not None
                else int(nodes[node_idx]["mesh"])
            )
            mesh_name = ref.mesh_name if ref is not None else meshes[mesh_idx].get("name")
            morph_name = ref.morph_name if ref is not None else None

            out_w, _ = _clamp_weight(contrib)
            src_bind_details.append(
                {
                    "node": node_idx,
                    "node_name": node_name if isinstance(node_name, str) else None,
                    "mesh": mesh_idx,
                    "mesh_name": mesh_name if isinstance(mesh_name, str) else None,
                    "index": target_idx,
                    "morph_name": morph_name,
                    "source_weight": round(src_weight, _WEIGHT_ROUND_DIGITS),
                    "output_weight": out_w,
                }
            )
        basis_sources.append(
            {
                "role": src.role,
                "source_preset": src.preset,
                "rule_weight": round(src.weight, _WEIGHT_ROUND_DIGITS),
                "effective_scale": round(scale, _WEIGHT_ROUND_DIGITS),
                "binds": src_bind_details,
            }
        )

    final_binds: list[dict[str, Any]] = []
    any_clamped = False
    for (node_idx, target_idx) in sorted(combined_raw.keys()):
        clamped_w, was_clamped = _clamp_weight(combined_raw[(node_idx, target_idx)])
        if was_clamped:
            any_clamped = True
        if clamped_w > _WEIGHT_EPSILON:
            final_binds.append(
                {
                    "node": node_idx,
                    "index": target_idx,
                    "weight": clamped_w,
                }
            )

    if not final_binds:
        return (
            None,
            None,
            {
                "rule_id": rule.rule_id,
                "source_kind": rule.source_kind,
                "reason": "zero_weight_result",
            },
        )

    basis: dict[str, Any] = {
        "rationale": rule.rationale,
        "combine_mode": rule.combine_mode,
        "clamped": any_clamped,
        "sources": basis_sources,
    }
    return final_binds, basis, None


def _evaluate_morph_rule(
    rule: SynthesisRule,
    morph_refs: Sequence[MorphTargetRef],
) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None, dict[str, Any] | None]:
    """Evaluate a ``source_kind == 'morphs'`` rule.

    Returns ``(binds, basis_dict, None)`` on success, or
    ``(None, None, failure_attempt_dict)`` on failure.
    """
    sources = rule.sources
    bindable_by_role: dict[str, list[_MorphMatch]] = {}
    unbindable_by_role: dict[str, list[_MorphMatch]] = {}

    for src in sources:
        assert isinstance(src, MorphSourceSpec)
        b_matches: list[_MorphMatch] = []
        u_matches: list[_MorphMatch] = []
        for ref in morph_refs:
            m = _match_morph_against_source(ref, src)
            if m is None:
                continue
            if ref.node_index is not None:
                b_matches.append(m)
            else:
                u_matches.append(m)
        b_matches.sort(key=_morph_match_sort_key)
        u_matches.sort(key=_morph_match_sort_key)
        bindable_by_role[src.role] = b_matches
        unbindable_by_role[src.role] = u_matches

    chosen_groups: list[list[tuple[MorphSourceSpec, _MorphMatch]]] = []
    saw_conflict = False

    if rule.require_same_node:
        candidate_nodes = sorted(
            {
                m.ref.node_index
                for matches in bindable_by_role.values()
                for m in matches
                if m.ref.node_index is not None
            }
        )
        for node_idx in candidate_nodes:
            per_source: list[tuple[MorphSourceSpec, _MorphMatch]] = []
            complete = True
            for src in sources:
                assert isinstance(src, MorphSourceSpec)
                node_matches = [
                    m
                    for m in bindable_by_role[src.role]
                    if m.ref.node_index == node_idx
                ]
                if not node_matches:
                    complete = False
                    break
                per_source.append((src, node_matches[0]))
            if not complete:
                continue
            if rule.require_distinct_morphs:
                keys = [
                    (m.ref.node_index, m.ref.target_index) for _, m in per_source
                ]
                if len(set(keys)) != len(keys):
                    saw_conflict = True
                    continue
            chosen_groups.append(per_source)
    else:
        if all(bindable_by_role[src.role] for src in sources):
            per_source = []
            for src in sources:
                assert isinstance(src, MorphSourceSpec)
                per_source.append((src, bindable_by_role[src.role][0]))
            if rule.require_distinct_morphs:
                keys = [
                    (m.ref.node_index, m.ref.target_index) for _, m in per_source
                ]
                if len(set(keys)) != len(keys):
                    saw_conflict = True
                else:
                    chosen_groups.append(per_source)
            else:
                chosen_groups.append(per_source)

    if not chosen_groups:
        missing_roles = [
            src.role for src in sources if not bindable_by_role[src.role]
        ]
        unbindable_roles = [
            src.role
            for src in sources
            if not bindable_by_role[src.role] and unbindable_by_role[src.role]
        ]
        if saw_conflict:
            reason = "shared_morph_conflict"
        elif unbindable_roles and len(unbindable_roles) == len(missing_roles):
            reason = "no_referencing_node"
        else:
            reason = "missing_required_sources"

        attempt: dict[str, Any] = {
            "rule_id": rule.rule_id,
            "source_kind": rule.source_kind,
            "reason": reason,
            "missing_sources": missing_roles,
        }
        if unbindable_roles:
            attempt["unbindable_sources"] = unbindable_roles
        if (
            rule.require_same_node
            and not missing_roles
            and not saw_conflict
        ):
            attempt["note"] = (
                "Required morphs exist on different nodes; require_same_node is true."
            )
        return None, None, attempt

    scales = _compute_effective_scales(
        rule.combine_mode,
        [src.weight for src in sources],
    )

    combined_raw: dict[tuple[int, int], float] = {}
    binds_by_role: dict[str, list[dict[str, Any]]] = {src.role: [] for src in sources}

    for group in chosen_groups:
        for (src, match), scale in zip(group, scales):
            ref = match.ref
            assert ref.node_index is not None
            key = (ref.node_index, ref.target_index)
            contrib = 1.0 * scale
            combined_raw[key] = combined_raw.get(key, 0.0) + contrib
            out_w, _ = _clamp_weight(contrib)
            binds_by_role[src.role].append(
                {
                    "node": ref.node_index,
                    "node_name": ref.node_name,
                    "mesh": ref.mesh_index,
                    "mesh_name": ref.mesh_name,
                    "index": ref.target_index,
                    "morph_name": ref.morph_name,
                    "match_type": match.match_type,
                    "matched_pattern": match.matched_pattern,
                    "source_weight": 1.0,
                    "output_weight": out_w,
                }
            )

    final_binds: list[dict[str, Any]] = []
    any_clamped = False
    for (node_idx, target_idx) in sorted(combined_raw.keys()):
        clamped_w, was_clamped = _clamp_weight(combined_raw[(node_idx, target_idx)])
        if was_clamped:
            any_clamped = True
        if clamped_w > _WEIGHT_EPSILON:
            final_binds.append(
                {
                    "node": node_idx,
                    "index": target_idx,
                    "weight": clamped_w,
                }
            )

    if not final_binds:
        return (
            None,
            None,
            {
                "rule_id": rule.rule_id,
                "source_kind": rule.source_kind,
                "reason": "zero_weight_result",
            },
        )

    basis_sources = [
        {
            "role": src.role,
            "rule_weight": round(src.weight, _WEIGHT_ROUND_DIGITS),
            "effective_scale": round(scale, _WEIGHT_ROUND_DIGITS),
            "binds": binds_by_role[src.role],
        }
        for src, scale in zip(sources, scales)
    ]
    basis: dict[str, Any] = {
        "rationale": rule.rationale,
        "combine_mode": rule.combine_mode,
        "clamped": any_clamped,
        "sources": basis_sources,
    }
    return final_binds, basis, None


def fill_missing_expressions(
    gltf: Mapping[str, Any],
    rules: SynthesisRuleSet | None = None,
    *,
    mapping_report: Mapping[str, Any] | None = None,
    target_presets: Sequence[str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Fill missing VRM 1.0 expression presets using external synthesis rules.

    Parameters
    ----------
    gltf:
        A glTF JSON dict (typically the mapped glTF output of
        ``convert_expressions.map_expressions``). Never mutated.
    rules:
        Validated ``SynthesisRuleSet`` loaded from an external JSON file.
        When ``None``, loads ``rules/expression_synthesis.json``.
    mapping_report:
        Optional mapping report dict returned by
        ``convert_expressions.map_expressions``. When provided (and
        ``target_presets`` is ``None``), its ``missing_presets`` list defines
        the candidate presets evaluated for synthesis.
    target_presets:
        Optional explicit sequence of preset names to evaluate. Takes
        precedence over ``mapping_report["missing_presets"]`` and
        ``rules.target_presets``.

    Returns
    -------
    tuple[dict[str, Any], dict[str, Any]]
        ``(new_gltf_dict, fill_report_dict)``.
    """
    validate_gltf(gltf)

    if rules is None:
        active_rules = load_synthesis_rules()
    elif isinstance(rules, SynthesisRuleSet):
        active_rules = rules
    else:
        raise ExpressionSynthesisRulesError(
            f"rules must be a SynthesisRuleSet or None, got {type(rules).__name__}."
        )

    validated_report_missing: list[str] | None = None
    if mapping_report is not None:
        validated_report_missing = _validate_mapping_report(mapping_report)

    validated_target_presets: list[str] | None = None
    if target_presets is not None:
        if isinstance(target_presets, (str, bytes)) or not isinstance(
            target_presets, Sequence
        ):
            raise ExpressionFillError(
                "target_presets must be a sequence of non-empty preset name strings."
            )
        seen_tp: set[str] = set()
        validated_target_presets = []
        for idx, p in enumerate(target_presets):
            if not isinstance(p, str) or not p.strip():
                raise ExpressionFillError(
                    f"target_presets[{idx}] must be a non-empty string."
                )
            if p not in seen_tp:
                seen_tp.add(p)
                validated_target_presets.append(p)

    result: dict[str, Any] = copy.deepcopy(dict(gltf))
    meshes: list[Mapping[str, Any]] = list(result.get("meshes", []))
    nodes: list[Mapping[str, Any]] = list(result.get("nodes") or [])

    existing_preset_map: dict[str, Any] = {}
    existing_ext = result.get("extensions")
    if isinstance(existing_ext, dict):
        existing_vrm = existing_ext.get("VRMC_vrm")
        if isinstance(existing_vrm, dict):
            existing_exp = existing_vrm.get("expressions")
            if isinstance(existing_exp, dict):
                raw_preset = existing_exp.get("preset")
                if isinstance(raw_preset, dict):
                    existing_preset_map = raw_preset

    preserved_preset_names: set[str] = set()
    preserved_presets_report: list[dict[str, Any]] = []
    existing_preset_morph_binds: dict[str, list[dict[str, Any]]] = {}

    for preset_name, preset_obj in existing_preset_map.items():
        if _is_preset_already_assigned(preset_obj):
            preserved_preset_names.add(preset_name)
            raw_binds = preset_obj.get("morphTargetBinds")
            binds_copy: list[dict[str, Any]] = []
            if isinstance(raw_binds, list):
                for bind in raw_binds:
                    if isinstance(bind, Mapping):
                        binds_copy.append(copy.deepcopy(dict(bind)))
            if binds_copy:
                existing_preset_morph_binds[preset_name] = binds_copy
            preserved_presets_report.append(
                {
                    "preset": preset_name,
                    "morph_target_binds": binds_copy,
                }
            )

    morph_refs = extract_morph_targets(result)
    morph_ref_by_key: dict[tuple[int, int], MorphTargetRef] = {}
    for ref in morph_refs:
        if ref.node_index is not None:
            morph_ref_by_key[(ref.node_index, ref.target_index)] = ref

    if validated_target_presets is not None:
        universe = validated_target_presets
    elif validated_report_missing is not None:
        universe = validated_report_missing
    else:
        universe = list(active_rules.target_presets)
        for rule in active_rules.rules:
            if rule.target_preset not in universe:
                universe.append(rule.target_preset)

    candidate_missing_presets = [
        p for p in universe if p not in preserved_preset_names
    ]

    rules_by_target: dict[str, list[tuple[int, SynthesisRule]]] = {}
    for idx, rule in enumerate(active_rules.rules):
        rules_by_target.setdefault(rule.target_preset, []).append((idx, rule))
    for preset_rules in rules_by_target.values():
        preset_rules.sort(key=lambda item: (-item[1].priority, item[0]))

    filled_report: list[dict[str, Any]] = []
    filled_binds_by_preset: dict[str, list[dict[str, Any]]] = {}
    remaining_missing_presets: list[str] = []
    unfilled_details: list[dict[str, Any]] = []

    for preset_name in candidate_missing_presets:
        candidate_rules = rules_by_target.get(preset_name, [])
        if not candidate_rules:
            remaining_missing_presets.append(preset_name)
            unfilled_details.append(
                {
                    "preset": preset_name,
                    "reason": "no_synthesis_rule",
                    "attempted_rules": [],
                }
            )
            continue

        attempted: list[dict[str, Any]] = []
        matched_rule: SynthesisRule | None = None
        matched_binds: list[dict[str, Any]] | None = None
        matched_basis: dict[str, Any] | None = None

        for _, rule in candidate_rules:
            if rule.source_kind == "presets":
                binds, basis, failure = _evaluate_preset_rule(
                    rule,
                    preserved_preset_names,
                    existing_preset_morph_binds,
                    morph_ref_by_key,
                    nodes,
                    meshes,
                )
            else:
                binds, basis, failure = _evaluate_morph_rule(rule, morph_refs)

            if binds is not None and basis is not None:
                matched_rule = rule
                matched_binds = binds
                matched_basis = basis
                break
            if failure is not None:
                attempted.append(failure)

        if matched_rule is not None and matched_binds is not None and matched_basis is not None:
            filled_binds_by_preset[preset_name] = matched_binds
            filled_entry: dict[str, Any] = {
                "preset": preset_name,
                "rule_id": matched_rule.rule_id,
                "source_kind": matched_rule.source_kind,
                "combine_mode": matched_rule.combine_mode,
                "morph_target_binds": copy.deepcopy(matched_binds),
                "basis": matched_basis,
            }
            if attempted:
                filled_entry["skipped_higher_priority_rules"] = attempted
            filled_report.append(filled_entry)
        else:
            remaining_missing_presets.append(preset_name)
            reasons = [a["reason"] for a in attempted]
            if "shared_morph_conflict" in reasons:
                top_reason = "shared_morph_conflict"
            elif "no_referencing_node" in reasons:
                top_reason = "no_referencing_node"
            elif "source_has_no_morph_binds" in reasons:
                top_reason = "source_has_no_morph_binds"
            elif "zero_weight_source" in reasons:
                top_reason = "zero_weight_source"
            else:
                top_reason = "missing_required_sources"
            unfilled_details.append(
                {
                    "preset": preset_name,
                    "reason": top_reason,
                    "attempted_rules": attempted,
                }
            )

    if filled_binds_by_preset:
        extensions = result.setdefault("extensions", {})
        vrm = extensions.setdefault(
            "VRMC_vrm", {"specVersion": active_rules.spec_version}
        )
        if "specVersion" not in vrm:
            vrm["specVersion"] = active_rules.spec_version
        expressions = vrm.setdefault("expressions", {})
        preset_map = expressions.setdefault("preset", {})

        ext_used = result.setdefault("extensionsUsed", [])
        if "VRMC_vrm" not in ext_used:
            ext_used.append("VRMC_vrm")

        for preset_name, binds in filled_binds_by_preset.items():
            existing_stub = preset_map.get(preset_name)
            if isinstance(existing_stub, dict):
                preset_entry = dict(existing_stub)
                preset_entry["morphTargetBinds"] = binds
                preset_entry.setdefault("isBinary", False)
                preset_entry.setdefault("overrideBlink", "none")
                preset_entry.setdefault("overrideLookAt", "none")
                preset_entry.setdefault("overrideMouth", "none")
            else:
                preset_entry = {
                    "morphTargetBinds": binds,
                    "isBinary": False,
                    "overrideBlink": "none",
                    "overrideLookAt": "none",
                    "overrideMouth": "none",
                }
            preset_map[preset_name] = preset_entry

    synthesized_bind_count = sum(
        len(entry["morph_target_binds"]) for entry in filled_report
    )

    report: dict[str, Any] = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "target_spec": active_rules.target_spec,
        "spec_version": active_rules.spec_version,
        "rules_source": active_rules.source_path,
        "summary": {
            "preserved_preset_count": len(preserved_preset_names),
            "input_missing_preset_count": len(candidate_missing_presets),
            "filled_preset_count": len(filled_report),
            "remaining_missing_preset_count": len(remaining_missing_presets),
            "synthesized_bind_count": synthesized_bind_count,
        },
        "filled": filled_report,
        "preserved_presets": preserved_presets_report,
        "missing_presets": remaining_missing_presets,
        "unfilled_details": unfilled_details,
    }

    return result, report


def _same_path(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return a.absolute() == b.absolute()


def fill_expressions_file(
    input_path: str | Path,
    output_path: str | Path,
    report_path: str | Path,
    *,
    rules_path: str | Path | None = None,
    mapping_report_path: str | Path | None = None,
    indent: int = 2,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run missing-expression synthesis on a glTF JSON file without modifying input.

    Aborts without creating or modifying any output files if validation,
    loading, or serialization fails.
    """
    if not _is_valid_int(indent) or indent < 0:
        raise ExpressionFillError(
            f"indent must be a non-negative integer, got {indent!r}."
        )

    in_path = Path(input_path)
    out_path = Path(output_path)
    rep_path = Path(report_path)
    resolved_rules_path = Path(rules_path) if rules_path is not None else DEFAULT_RULES_PATH
    map_rep_path = Path(mapping_report_path) if mapping_report_path is not None else None

    if _same_path(in_path, out_path):
        raise ExpressionFillError(
            f"Refusing to overwrite input file: output path '{out_path}' "
            f"resolves to input path '{in_path}'."
        )
    if _same_path(in_path, rep_path):
        raise ExpressionFillError(
            f"Refusing to overwrite input file: report path '{rep_path}' "
            f"resolves to input path '{in_path}'."
        )
    if _same_path(out_path, rep_path):
        raise ExpressionFillError(
            f"Output path '{out_path}' and report path '{rep_path}' must be different files."
        )
    if _same_path(out_path, resolved_rules_path) or _same_path(rep_path, resolved_rules_path):
        raise ExpressionFillError(
            f"Refusing to overwrite synthesis rules file '{resolved_rules_path}'."
        )
    if map_rep_path is not None and (
        _same_path(out_path, map_rep_path) or _same_path(rep_path, map_rep_path)
    ):
        raise ExpressionFillError(
            f"Refusing to overwrite mapping report file '{map_rep_path}'."
        )

    if not in_path.is_file():
        raise ExpressionFillError(f"Input glTF file not found: '{in_path}'.")

    try:
        raw_text = in_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ExpressionFillError(
            f"Failed to read input glTF file '{in_path}': {exc}"
        ) from exc

    try:
        gltf = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ExpressionFillError(
            f"Invalid JSON in input glTF file '{in_path}': {exc}"
        ) from exc

    mapping_report: Mapping[str, Any] | None = None
    if map_rep_path is not None:
        if not map_rep_path.is_file():
            raise ExpressionFillError(
                f"Mapping report file not found: '{map_rep_path}'."
            )
        try:
            raw_map_rep = map_rep_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ExpressionFillError(
                f"Failed to read mapping report file '{map_rep_path}': {exc}"
            ) from exc
        try:
            mapping_report = json.loads(raw_map_rep)
        except json.JSONDecodeError as exc:
            raise ExpressionFillError(
                f"Invalid JSON in mapping report file '{map_rep_path}': {exc}"
            ) from exc

    rules = load_synthesis_rules(resolved_rules_path)
    filled_gltf, report = fill_missing_expressions(
        gltf,
        rules=rules,
        mapping_report=mapping_report,
    )

    try:
        filled_text = (
            json.dumps(
                filled_gltf,
                indent=indent,
                ensure_ascii=False,
                allow_nan=False,
            )
            + "\n"
        )
        report_text = (
            json.dumps(
                report,
                indent=indent,
                ensure_ascii=False,
                allow_nan=False,
            )
            + "\n"
        )
    except (TypeError, ValueError) as exc:
        raise ExpressionFillError(
            f"Failed to serialize expression fill output to JSON: {exc}"
        ) from exc

    out_path.parent.mkdir(parents=True, exist_ok=True)
    rep_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(filled_text, encoding="utf-8")
    rep_path.write_text(report_text, encoding="utf-8")

    return filled_gltf, report


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="convert_expression_fill.py",
        description=(
            "Fill missing VRM 1.0 expression presets by synthesizing weighted "
            "morph target binds from existing presets or morph targets based on "
            "an external JSON rules file. Never overwrites existing presets or "
            "the input file."
        ),
    )
    parser.add_argument(
        "input",
        help=(
            "Path to the input glTF JSON file "
            "(typically the mapped output from convert_expressions.py)."
        ),
    )
    parser.add_argument(
        "-r",
        "--rules",
        default=None,
        help=(
            "Path to the external expression synthesis rules JSON "
            "(default: rules/expression_synthesis.json)."
        ),
    )
    parser.add_argument(
        "--mapping-report",
        default=None,
        help=(
            "Optional path to the mapping report JSON produced by "
            "convert_expressions.py."
        ),
    )
    parser.add_argument(
        "-o",
        "--output",
        default=None,
        help=(
            "Output path for the filled glTF JSON "
            "(default: <input_dir>/<input_stem>.filled.json)."
        ),
    )
    parser.add_argument(
        "--report",
        default=None,
        help=(
            "Output path for the fill report JSON "
            "(default: <input_dir>/<input_stem>.fill_report.json)."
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
        else in_path.with_name(f"{in_path.stem}.filled.json")
    )
    rep_path = (
        Path(args.report)
        if args.report is not None
        else in_path.with_name(f"{in_path.stem}.fill_report.json")
    )

    try:
        _, report = fill_expressions_file(
            input_path=in_path,
            output_path=out_path,
            report_path=rep_path,
            rules_path=args.rules,
            mapping_report_path=args.mapping_report,
            indent=args.indent,
        )
    except (ExpressionFillError, ExpressionSynthesisRulesError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    s = report["summary"]
    print(
        f"Expression fill complete: "
        f"{s['filled_preset_count']} preset(s) synthesized "
        f"({s['preserved_preset_count']} preserved, "
        f"{s['remaining_missing_preset_count']} still missing), "
        f"{s['synthesized_bind_count']} morph bind(s) generated."
    )
    print(f"Filled JSON: {out_path}")
    print(f"Fill report: {rep_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
