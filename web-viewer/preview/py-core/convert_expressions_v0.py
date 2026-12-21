"""Automatic VRM 0.x BlendShapeMaster preset mapping from glTF morph target names.

Reuses the VRM 1.0 expression mapping dictionary (``rules/expression_presets.json``)
and confidence scoring logic from ``convert_expressions.py`` without modifying
its public API, projecting matched presets onto VRM 0.x ``BlendShapeMaster``
presets via an external JSON mapping table (default:
``rules/expression_presets_v0.json``).

Presets whose meaning differs between VRM 1.0 and VRM 0.x (such as VRM 1.0
``relaxed`` vs VRM 0.x ``Fun``) or that have no standard VRM 0.x preset (such
as ``surprised``) are NOT auto-mapped and are explicitly reported as having no
correspondence. Low-confidence matches remain proposals only (following the
1.0 threshold policy: ``0.70`` auto-apply, ``0.40`` proposal floor). Existing
``BlendShapeGroup`` assignments are never overwritten, the input dict is never
mutated, and the input file is never overwritten.

Uses the Python standard library only and performs no network access.
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from convert_expressions import (
    DEFAULT_AUTO_APPLY_THRESHOLD,
    DEFAULT_DICTIONARY_PATH,
    DEFAULT_PROPOSAL_THRESHOLD,
    CandidateMatch,
    ExpressionDictionary,
    ExpressionDictionaryError,
    load_expression_dictionary,
    score_morph_name,
)

V0_MAPPING_SCHEMA_VERSIONS = frozenset({1})
REPORT_SCHEMA_VERSION = 1

DEFAULT_V0_MAPPING_PATH = (
    Path(__file__).resolve().parent / "rules" / "expression_presets_v0.json"
)

# VRM 0.x BlendShapeBind.weight uses a 0..100 percentage scale (unlike VRM 1.0 0..1).
DEFAULT_VRM0_BIND_WEIGHT = 100.0

STANDARD_VRM0_PRESETS: tuple[str, ...] = (
    "joy",
    "angry",
    "sorrow",
    "fun",
    "neutral",
    "blink",
    "blink_l",
    "blink_r",
    "lookup",
    "lookdown",
    "lookleft",
    "lookright",
    "a",
    "i",
    "u",
    "e",
    "o",
)

_MATCH_TYPE_PRIORITY: dict[str, int] = {
    "exact": 3,
    "partial": 2,
    "fuzzy": 1,
}


class V0PresetMappingError(ValueError):
    """Raised when a VRM 0.x preset mapping JSON file cannot be loaded or validated."""


class ExpressionV0MappingError(ValueError):
    """Raised when glTF input data, thresholds, or CLI paths fail validation."""


@dataclass(frozen=True)
class V0PresetSpec:
    """Definition of a single VRM 0.x BlendShapeMaster preset."""

    preset: str
    name: str
    category: str
    note: str | None = None


@dataclass(frozen=True)
class UnmappedPresetNotice:
    """Explicit declaration that a preset has no 1.0 <-> 0.x correspondence."""

    preset: str
    reason: str
    related_preset: str | None = None
    note: str | None = None


@dataclass(frozen=True)
class V0PresetMapping:
    """Validated external VRM 1.0 -> VRM 0.x preset mapping table."""

    schema_version: int
    target_spec: str
    spec_version: str
    vrm0_presets: dict[str, V0PresetSpec]
    vrm1_to_vrm0: dict[str, str]
    unmapped_vrm1: dict[str, UnmappedPresetNotice]
    unmapped_vrm0: dict[str, UnmappedPresetNotice]
    source_dictionary: str | None = None
    description: str | None = None


@dataclass(frozen=True)
class MeshMorphTargetRef:
    """Reference to a morph target discovered on a glTF mesh (VRM 0.x binds by mesh)."""

    mesh_index: int
    mesh_name: str | None
    target_index: int
    morph_name: str


def _is_valid_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def resolve_v0_mapping_path(path: str | Path | None = None) -> Path:
    """Resolve the VRM 0.x preset mapping JSON path."""
    if path is None:
        return DEFAULT_V0_MAPPING_PATH
    return Path(path)


def load_v0_preset_mapping(path: str | Path | None = None) -> V0PresetMapping:
    """Load and validate an external JSON VRM 1.0 -> VRM 0.x preset mapping file."""
    map_path = resolve_v0_mapping_path(path)
    try:
        raw_text = map_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise V0PresetMappingError(
            f"Failed to read VRM 0.x preset mapping '{map_path}': {exc}"
        ) from exc

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise V0PresetMappingError(
            f"Invalid JSON in VRM 0.x preset mapping '{map_path}': {exc}"
        ) from exc

    if not isinstance(data, dict):
        raise V0PresetMappingError(
            f"VRM 0.x preset mapping root must be a JSON object, got {type(data).__name__}."
        )

    schema_version = data.get("schema_version")
    if (
        not _is_valid_int(schema_version)
        or schema_version not in V0_MAPPING_SCHEMA_VERSIONS
    ):
        raise V0PresetMappingError(
            f"Unsupported or missing 'schema_version': {schema_version!r} "
            f"(supported: {sorted(V0_MAPPING_SCHEMA_VERSIONS)})."
        )

    target_spec = data.get("target_spec", "VRM")
    spec_version = data.get("spec_version", "0.0")
    source_dictionary = data.get("source_dictionary")
    description = data.get("description")
    if not isinstance(target_spec, str) or not target_spec.strip():
        raise V0PresetMappingError("'target_spec' must be a non-empty string.")
    if not isinstance(spec_version, str) or not spec_version.strip():
        raise V0PresetMappingError("'spec_version' must be a non-empty string.")
    if source_dictionary is not None and (
        not isinstance(source_dictionary, str) or not source_dictionary.strip()
    ):
        raise V0PresetMappingError(
            "'source_dictionary' must be a non-empty string or null."
        )
    if description is not None and not isinstance(description, str):
        raise V0PresetMappingError("'description' must be a string or null.")

    raw_vrm0_presets = data.get("vrm0_presets")
    if not isinstance(raw_vrm0_presets, dict) or not raw_vrm0_presets:
        raise V0PresetMappingError(
            "VRM 0.x preset mapping must contain a non-empty 'vrm0_presets' object."
        )

    vrm0_presets: dict[str, V0PresetSpec] = {}
    for preset_key, spec in raw_vrm0_presets.items():
        if not isinstance(preset_key, str) or not preset_key.strip():
            raise V0PresetMappingError(
                "All keys in 'vrm0_presets' must be non-empty strings."
            )
        normalized_key = preset_key.strip().lower()
        if preset_key != normalized_key:
            raise V0PresetMappingError(
                f"VRM 0.x preset key '{preset_key}' must be trimmed lowercase "
                f"(expected '{normalized_key}')."
            )
        if normalized_key == "unknown":
            raise V0PresetMappingError(
                "'unknown' is reserved for custom VRM 0.x clips and cannot be "
                "declared in 'vrm0_presets'."
            )
        if not isinstance(spec, dict):
            raise V0PresetMappingError(
                f"vrm0_presets['{preset_key}'] must be a JSON object."
            )
        name = spec.get("name")
        if not isinstance(name, str) or not name.strip():
            raise V0PresetMappingError(
                f"vrm0_presets['{preset_key}'].name must be a non-empty string."
            )
        category = spec.get("category", "custom")
        if not isinstance(category, str) or not category.strip():
            raise V0PresetMappingError(
                f"vrm0_presets['{preset_key}'].category must be a non-empty string."
            )
        note = spec.get("note")
        if note is not None and not isinstance(note, str):
            raise V0PresetMappingError(
                f"vrm0_presets['{preset_key}'].note must be a string or null."
            )
        vrm0_presets[preset_key] = V0PresetSpec(
            preset=preset_key,
            name=name.strip(),
            category=category.strip(),
            note=note,
        )

    raw_v1_to_v0 = data.get("vrm1_to_vrm0")
    if not isinstance(raw_v1_to_v0, dict):
        raise V0PresetMappingError(
            "VRM 0.x preset mapping must contain a 'vrm1_to_vrm0' object."
        )

    vrm1_to_vrm0: dict[str, str] = {}
    for v1_name, v0_name in raw_v1_to_v0.items():
        if not isinstance(v1_name, str) or not v1_name.strip():
            raise V0PresetMappingError(
                "All keys in 'vrm1_to_vrm0' must be non-empty strings."
            )
        if not isinstance(v0_name, str) or not v0_name.strip():
            raise V0PresetMappingError(
                f"vrm1_to_vrm0['{v1_name}'] must be a non-empty string."
            )
        if v0_name not in vrm0_presets:
            raise V0PresetMappingError(
                f"vrm1_to_vrm0['{v1_name}'] references unknown VRM 0.x preset '{v0_name}'."
            )
        vrm1_to_vrm0[v1_name] = v0_name

    mapped_vrm0_targets = set(vrm1_to_vrm0.values())

    unmapped_vrm1: dict[str, UnmappedPresetNotice] = {}
    unmapped_vrm0: dict[str, UnmappedPresetNotice] = {}
    raw_unmapped = data.get("unmapped_presets")
    if raw_unmapped is not None:
        if not isinstance(raw_unmapped, dict):
            raise V0PresetMappingError("'unmapped_presets' must be a JSON object or null.")

        raw_v1_unmapped = raw_unmapped.get("vrm1_without_vrm0")
        if raw_v1_unmapped is not None:
            if not isinstance(raw_v1_unmapped, dict):
                raise V0PresetMappingError(
                    "'unmapped_presets.vrm1_without_vrm0' must be a JSON object."
                )
            for v1_name, entry in raw_v1_unmapped.items():
                if not isinstance(v1_name, str) or not v1_name.strip():
                    raise V0PresetMappingError(
                        "All keys in 'vrm1_without_vrm0' must be non-empty strings."
                    )
                if v1_name in vrm1_to_vrm0:
                    raise V0PresetMappingError(
                        f"VRM 1.0 preset '{v1_name}' cannot appear in both "
                        "'vrm1_to_vrm0' and 'unmapped_presets.vrm1_without_vrm0'."
                    )
                if not isinstance(entry, dict):
                    raise V0PresetMappingError(
                        f"vrm1_without_vrm0['{v1_name}'] must be a JSON object."
                    )
                reason = entry.get("reason")
                if not isinstance(reason, str) or not reason.strip():
                    raise V0PresetMappingError(
                        f"vrm1_without_vrm0['{v1_name}'].reason must be a non-empty string."
                    )
                related = entry.get("related_vrm0_preset")
                if related is not None:
                    if not isinstance(related, str) or related not in vrm0_presets:
                        raise V0PresetMappingError(
                            f"vrm1_without_vrm0['{v1_name}'].related_vrm0_preset "
                            f"must be null or a valid key in 'vrm0_presets', got {related!r}."
                        )
                note = entry.get("note")
                if note is not None and not isinstance(note, str):
                    raise V0PresetMappingError(
                        f"vrm1_without_vrm0['{v1_name}'].note must be a string or null."
                    )
                unmapped_vrm1[v1_name] = UnmappedPresetNotice(
                    preset=v1_name,
                    reason=reason.strip(),
                    related_preset=related,
                    note=note,
                )

        raw_v0_unmapped = raw_unmapped.get("vrm0_without_vrm1")
        if raw_v0_unmapped is not None:
            if not isinstance(raw_v0_unmapped, dict):
                raise V0PresetMappingError(
                    "'unmapped_presets.vrm0_without_vrm1' must be a JSON object."
                )
            for v0_name, entry in raw_v0_unmapped.items():
                if not isinstance(v0_name, str) or v0_name not in vrm0_presets:
                    raise V0PresetMappingError(
                        f"vrm0_without_vrm1 key '{v0_name}' must exist in 'vrm0_presets'."
                    )
                if v0_name in mapped_vrm0_targets:
                    raise V0PresetMappingError(
                        f"VRM 0.x preset '{v0_name}' cannot appear in both "
                        "'vrm1_to_vrm0' targets and 'unmapped_presets.vrm0_without_vrm1'."
                    )
                if not isinstance(entry, dict):
                    raise V0PresetMappingError(
                        f"vrm0_without_vrm1['{v0_name}'] must be a JSON object."
                    )
                reason = entry.get("reason")
                if not isinstance(reason, str) or not reason.strip():
                    raise V0PresetMappingError(
                        f"vrm0_without_vrm1['{v0_name}'].reason must be a non-empty string."
                    )
                related = entry.get("related_vrm1_preset")
                if related is not None and (
                    not isinstance(related, str) or not related.strip()
                ):
                    raise V0PresetMappingError(
                        f"vrm0_without_vrm1['{v0_name}'].related_vrm1_preset "
                        "must be a non-empty string or null."
                    )
                note = entry.get("note")
                if note is not None and not isinstance(note, str):
                    raise V0PresetMappingError(
                        f"vrm0_without_vrm1['{v0_name}'].note must be a string or null."
                    )
                unmapped_vrm0[v0_name] = UnmappedPresetNotice(
                    preset=v0_name,
                    reason=reason.strip(),
                    related_preset=related,
                    note=note,
                )

    return V0PresetMapping(
        schema_version=schema_version,
        target_spec=target_spec.strip(),
        spec_version=spec_version.strip(),
        vrm0_presets=vrm0_presets,
        vrm1_to_vrm0=vrm1_to_vrm0,
        unmapped_vrm1=unmapped_vrm1,
        unmapped_vrm0=unmapped_vrm0,
        source_dictionary=source_dictionary,
        description=description,
    )


def validate_gltf_v0(gltf: Mapping[str, Any]) -> None:
    """Validate structural invariants of a glTF JSON dict for VRM 0.x mapping."""
    if not isinstance(gltf, Mapping):
        raise ExpressionV0MappingError(
            f"Invalid glTF input: expected a JSON object (dict), got {type(gltf).__name__}."
        )

    meshes = gltf.get("meshes")
    if not isinstance(meshes, list):
        raise ExpressionV0MappingError(
            "Invalid glTF input: 'meshes' must be a list of mesh objects."
        )
    for idx, mesh in enumerate(meshes):
        if not isinstance(mesh, Mapping):
            raise ExpressionV0MappingError(
                f"Invalid glTF input: meshes[{idx}] must be an object (dict)."
            )
        extras = mesh.get("extras")
        if extras is not None:
            if not isinstance(extras, Mapping):
                raise ExpressionV0MappingError(
                    f"Invalid glTF input: meshes[{idx}].extras must be an object."
                )
            target_names = extras.get("targetNames")
            if target_names is not None and (
                not isinstance(target_names, list)
                or not all(isinstance(name, str) for name in target_names)
            ):
                raise ExpressionV0MappingError(
                    f"Invalid glTF input: meshes[{idx}].extras.targetNames "
                    "must be a list of strings."
                )
        primitives = mesh.get("primitives")
        if primitives is not None:
            if not isinstance(primitives, list) or not all(
                isinstance(p, Mapping) for p in primitives
            ):
                raise ExpressionV0MappingError(
                    f"Invalid glTF input: meshes[{idx}].primitives must be a list of objects."
                )

    nodes = gltf.get("nodes")
    if nodes is not None:
        if not isinstance(nodes, list):
            raise ExpressionV0MappingError(
                "Invalid glTF input: 'nodes' must be a list of node objects."
            )
        for idx, node in enumerate(nodes):
            if not isinstance(node, Mapping):
                raise ExpressionV0MappingError(
                    f"Invalid glTF input: nodes[{idx}] must be an object (dict)."
                )
            if "mesh" in node and node["mesh"] is not None:
                mesh_idx = node["mesh"]
                if not _is_valid_int(mesh_idx) or not (0 <= mesh_idx < len(meshes)):
                    raise ExpressionV0MappingError(
                        f"Invalid glTF input: nodes[{idx}].mesh ({mesh_idx!r}) "
                        f"is out of range for {len(meshes)} mesh(es)."
                    )

    for ext_list_key in ("extensionsUsed", "extensionsRequired"):
        if ext_list_key in gltf and gltf[ext_list_key] is not None:
            ext_list = gltf[ext_list_key]
            if not isinstance(ext_list, list) or not all(
                isinstance(item, str) for item in ext_list
            ):
                raise ExpressionV0MappingError(
                    f"Invalid glTF input: '{ext_list_key}' must be a list of strings."
                )

    extensions = gltf.get("extensions")
    if extensions is not None:
        if not isinstance(extensions, Mapping):
            raise ExpressionV0MappingError(
                "Invalid glTF input: 'extensions' must be an object (dict)."
            )
        vrm = extensions.get("VRM")
        if vrm is not None:
            if not isinstance(vrm, Mapping):
                raise ExpressionV0MappingError(
                    "Invalid glTF input: 'extensions.VRM' must be an object."
                )
            bsm = vrm.get("blendShapeMaster")
            if bsm is not None:
                if not isinstance(bsm, Mapping):
                    raise ExpressionV0MappingError(
                        "Invalid glTF input: 'extensions.VRM.blendShapeMaster' "
                        "must be an object."
                    )
                groups = bsm.get("blendShapeGroups")
                if groups is not None:
                    if not isinstance(groups, list):
                        raise ExpressionV0MappingError(
                            "Invalid glTF input: "
                            "'extensions.VRM.blendShapeMaster.blendShapeGroups' "
                            "must be a list."
                        )
                    for g_idx, group in enumerate(groups):
                        if not isinstance(group, Mapping):
                            raise ExpressionV0MappingError(
                                f"Invalid glTF input: blendShapeGroups[{g_idx}] "
                                "must be an object."
                            )
                        binds = group.get("binds")
                        if binds is not None and (
                            not isinstance(binds, list)
                            or not all(isinstance(b, Mapping) for b in binds)
                        ):
                            raise ExpressionV0MappingError(
                                f"Invalid glTF input: blendShapeGroups[{g_idx}].binds "
                                "must be a list of objects."
                            )
                        mat_vals = group.get("materialValues")
                        if mat_vals is not None and not isinstance(mat_vals, list):
                            raise ExpressionV0MappingError(
                                f"Invalid glTF input: "
                                f"blendShapeGroups[{g_idx}].materialValues "
                                "must be a list."
                            )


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


def extract_mesh_morph_targets(gltf: Mapping[str, Any]) -> list[MeshMorphTargetRef]:
    """Extract all morph target references per mesh from a validated glTF dict.

    VRM 0.x ``BlendShapeBind`` references ``(mesh, index)`` directly rather than
    ``(node, index)``, so each morph target is emitted once per mesh.
    """
    meshes: list[Mapping[str, Any]] = list(gltf.get("meshes", []))
    refs: list[MeshMorphTargetRef] = []
    for mesh_idx, mesh in enumerate(meshes):
        target_names = _extract_mesh_target_names(mesh)
        if not target_names:
            continue
        mesh_name = mesh.get("name")
        mesh_name_str = mesh_name if isinstance(mesh_name, str) else None
        for target_idx, morph_name in enumerate(target_names):
            refs.append(
                MeshMorphTargetRef(
                    mesh_index=mesh_idx,
                    mesh_name=mesh_name_str,
                    target_index=target_idx,
                    morph_name=morph_name,
                )
            )
    return refs


def _normalize_vrm0_preset_name(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    norm = raw.strip().lower()
    if not norm or norm == "unknown":
        return None
    return norm


def _is_group_already_assigned(group: Mapping[str, Any]) -> bool:
    """Return True if a VRM 0.x BlendShapeGroup already has active binds or materialValues."""
    binds = group.get("binds")
    if isinstance(binds, list) and len(binds) > 0:
        return True
    material_values = group.get("materialValues")
    if isinstance(material_values, list) and len(material_values) > 0:
        return True
    return False


def _validate_thresholds(
    confidence_threshold: float, proposal_threshold: float
) -> None:
    if not _is_finite_number(confidence_threshold) or not (
        0.0 < float(confidence_threshold) <= 1.0
    ):
        raise ExpressionV0MappingError(
            f"confidence_threshold must be a finite number in (0.0, 1.0], "
            f"got {confidence_threshold!r}."
        )
    if not _is_finite_number(proposal_threshold) or not (
        0.0 < float(proposal_threshold) <= 1.0
    ):
        raise ExpressionV0MappingError(
            f"proposal_threshold must be a finite number in (0.0, 1.0], "
            f"got {proposal_threshold!r}."
        )
    if float(proposal_threshold) > float(confidence_threshold):
        raise ExpressionV0MappingError(
            f"proposal_threshold ({proposal_threshold}) must not exceed "
            f"confidence_threshold ({confidence_threshold})."
        )


def _format_candidate(
    cand: CandidateMatch, mapping: V0PresetMapping
) -> dict[str, Any]:
    v0_key = mapping.vrm1_to_vrm0.get(cand.preset)
    v0_spec = mapping.vrm0_presets.get(v0_key) if v0_key is not None else None
    return {
        "vrm1_preset": cand.preset,
        "vrm0_preset": v0_key,
        "vrm0_group_name": v0_spec.name if v0_spec is not None else None,
        "has_vrm0_correspondence": v0_key is not None,
        "match_type": cand.match_type,
        "confidence": cand.confidence,
        "matched_pattern": cand.matched_pattern,
    }


def map_expressions_v0(
    gltf: Mapping[str, Any],
    dictionary: ExpressionDictionary | None = None,
    v0_mapping: V0PresetMapping | None = None,
    *,
    confidence_threshold: float = DEFAULT_AUTO_APPLY_THRESHOLD,
    proposal_threshold: float = DEFAULT_PROPOSAL_THRESHOLD,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Map morph targets in a glTF JSON dict to VRM 0.x BlendShapeMaster presets.

    Reuses ``convert_expressions.py``'s dictionary and confidence scoring logic,
    projects matched VRM 1.0 presets through the external VRM 0.x mapping table,
    refuses to auto-map meaning-shifted/unmapped presets (e.g. ``relaxed`` vs
    ``Fun``, ``surprised``), preserves all already-assigned BlendShapeGroups,
    and returns ``(new_gltf_dict, report_dict)`` without mutating ``gltf``.
    """
    validate_gltf_v0(gltf)
    _validate_thresholds(confidence_threshold, proposal_threshold)

    active_dict = (
        dictionary if dictionary is not None else load_expression_dictionary()
    )
    active_mapping = (
        v0_mapping if v0_mapping is not None else load_v0_preset_mapping()
    )

    result: dict[str, Any] = copy.deepcopy(dict(gltf))

    # Inspect existing VRM 0.x BlendShapeGroups.
    existing_groups: list[dict[str, Any]] = []
    existing_ext = result.get("extensions")
    if isinstance(existing_ext, dict):
        existing_vrm = existing_ext.get("VRM")
        if isinstance(existing_vrm, dict):
            existing_bsm = existing_vrm.get("blendShapeMaster")
            if isinstance(existing_bsm, dict):
                raw_groups = existing_bsm.get("blendShapeGroups")
                if isinstance(raw_groups, list):
                    existing_groups = raw_groups

    preserved_preset_names: set[str] = set()
    preserved_presets_report: list[dict[str, Any]] = []
    pre_bound_morph_keys: set[tuple[int, int]] = set()
    empty_stub_indices: dict[str, int] = {}

    for g_idx, group in enumerate(existing_groups):
        preset_norm = _normalize_vrm0_preset_name(group.get("presetName"))
        if preset_norm is None:
            continue
        if _is_group_already_assigned(group):
            preserved_preset_names.add(preset_norm)
            binds_copy: list[dict[str, Any]] = []
            raw_binds = group.get("binds")
            if isinstance(raw_binds, list):
                for bind in raw_binds:
                    if isinstance(bind, Mapping):
                        binds_copy.append(copy.deepcopy(dict(bind)))
                        mesh_idx = bind.get("mesh")
                        target_idx = bind.get("index")
                        if _is_valid_int(mesh_idx) and _is_valid_int(target_idx):
                            pre_bound_morph_keys.add((mesh_idx, target_idx))
            mat_vals_copy: list[Any] = []
            raw_mats = group.get("materialValues")
            if isinstance(raw_mats, list):
                mat_vals_copy = copy.deepcopy(raw_mats)

            raw_group_name = group.get("name")
            if isinstance(raw_group_name, str) and raw_group_name.strip():
                group_name = raw_group_name
            elif preset_norm in active_mapping.vrm0_presets:
                group_name = active_mapping.vrm0_presets[preset_norm].name
            else:
                group_name = str(group.get("presetName", preset_norm))

            preserved_presets_report.append(
                {
                    "preset": preset_norm,
                    "raw_preset_name": str(group.get("presetName", "")),
                    "group_name": group_name,
                    "binds": binds_copy,
                    "material_values": mat_vals_copy,
                }
            )
        else:
            empty_stub_indices.setdefault(preset_norm, g_idx)

    morph_refs = extract_mesh_morph_targets(result)

    proposals_report: list[dict[str, Any]] = []
    no_correspondence_morphs: list[dict[str, Any]] = []
    unassigned_report: list[dict[str, Any]] = []
    contenders: dict[tuple[str, int], list[tuple[MeshMorphTargetRef, list[CandidateMatch]]]] = {}
    unmapped_vrm1_hit_counts: dict[str, int] = {}
    pre_assigned_morph_count = 0

    def _record_proposal(
        ref: MeshMorphTargetRef,
        candidates: list[CandidateMatch],
        recommended_v0: str | None,
        reason: str,
    ) -> None:
        top = candidates[0]
        rec_spec = (
            active_mapping.vrm0_presets.get(recommended_v0)
            if recommended_v0 is not None
            else None
        )
        proposals_report.append(
            {
                "morph_name": ref.morph_name,
                "mesh": ref.mesh_index,
                "mesh_name": ref.mesh_name,
                "index": ref.target_index,
                "reason": reason,
                "recommended_preset": recommended_v0,
                "recommended_group_name": rec_spec.name if rec_spec is not None else None,
                "vrm1_preset": top.preset,
                "match_type": top.match_type,
                "confidence": top.confidence,
                "matched_pattern": top.matched_pattern,
                "candidates": [_format_candidate(c, active_mapping) for c in candidates],
            }
        )
        unassigned_report.append(
            {
                "morph_name": ref.morph_name,
                "mesh": ref.mesh_index,
                "mesh_name": ref.mesh_name,
                "index": ref.target_index,
                "reason": reason,
                "has_proposal": True,
                "matched_vrm1_preset": top.preset,
            }
        )

    def _record_no_correspondence(
        ref: MeshMorphTargetRef,
        candidates: list[CandidateMatch],
    ) -> None:
        top = candidates[0]
        notice = active_mapping.unmapped_vrm1.get(top.preset)
        if notice is not None:
            reason = notice.reason
            related_v0 = notice.related_preset
            related_v0_name = (
                active_mapping.vrm0_presets[related_v0].name
                if related_v0 is not None and related_v0 in active_mapping.vrm0_presets
                else None
            )
            note = notice.note
        else:
            reason = "unmapped_vrm1_preset"
            related_v0 = None
            related_v0_name = None
            note = (
                f"VRM 1.0 preset '{top.preset}' has no mapping in the VRM 0.x "
                "preset mapping table."
            )

        unmapped_vrm1_hit_counts[top.preset] = (
            unmapped_vrm1_hit_counts.get(top.preset, 0) + 1
        )
        no_correspondence_morphs.append(
            {
                "morph_name": ref.morph_name,
                "mesh": ref.mesh_index,
                "mesh_name": ref.mesh_name,
                "index": ref.target_index,
                "matched_vrm1_preset": top.preset,
                "match_type": top.match_type,
                "confidence": top.confidence,
                "matched_pattern": top.matched_pattern,
                "reason": reason,
                "related_vrm0_preset": related_v0,
                "related_vrm0_group_name": related_v0_name,
                "note": note,
                "candidates": [_format_candidate(c, active_mapping) for c in candidates],
            }
        )
        unassigned_report.append(
            {
                "morph_name": ref.morph_name,
                "mesh": ref.mesh_index,
                "mesh_name": ref.mesh_name,
                "index": ref.target_index,
                "reason": "no_vrm0_correspondence",
                "has_proposal": False,
                "matched_vrm1_preset": top.preset,
            }
        )

    for ref in morph_refs:
        if (ref.mesh_index, ref.target_index) in pre_bound_morph_keys:
            pre_assigned_morph_count += 1
            continue

        candidates = score_morph_name(
            ref.morph_name,
            active_dict,
            proposal_threshold=proposal_threshold,
        )
        if not candidates:
            unassigned_report.append(
                {
                    "morph_name": ref.morph_name,
                    "mesh": ref.mesh_index,
                    "mesh_name": ref.mesh_name,
                    "index": ref.target_index,
                    "reason": "no_match",
                    "has_proposal": False,
                    "matched_vrm1_preset": None,
                }
            )
            continue

        top = candidates[0]

        is_ambiguous = (
            len(candidates) >= 2
            and top.match_type != "exact"
            and top.match_type == candidates[1].match_type
            and math.isclose(
                top.confidence, candidates[1].confidence, rel_tol=0.0, abs_tol=1e-9
            )
        )
        if is_ambiguous:
            tied = [
                c
                for c in candidates
                if c.match_type == top.match_type
                and math.isclose(c.confidence, top.confidence, rel_tol=0.0, abs_tol=1e-9)
            ]
            if any(c.preset in active_mapping.vrm1_to_vrm0 for c in tied):
                _record_proposal(
                    ref,
                    candidates,
                    active_mapping.vrm1_to_vrm0.get(top.preset),
                    "ambiguous_candidates",
                )
            else:
                _record_no_correspondence(ref, candidates)
            continue

        v0_preset = active_mapping.vrm1_to_vrm0.get(top.preset)
        if v0_preset is None:
            _record_no_correspondence(ref, candidates)
            continue

        if top.confidence < confidence_threshold:
            _record_proposal(ref, candidates, v0_preset, "low_confidence")
            continue

        if v0_preset in preserved_preset_names:
            _record_proposal(ref, candidates, v0_preset, "preset_already_assigned")
            continue

        contenders.setdefault((v0_preset, ref.mesh_index), []).append((ref, candidates))

    # Resolve conflicts per (v0_preset, mesh_index): at most one morph per mesh per preset.
    winners_by_preset: dict[str, list[tuple[MeshMorphTargetRef, list[CandidateMatch]]]] = {}

    for (v0_preset, _mesh_idx), group in sorted(contenders.items()):
        group.sort(
            key=lambda item: (
                -item[1][0].confidence,
                -_MATCH_TYPE_PRIORITY[item[1][0].match_type],
                -len(item[1][0].matched_pattern),
                item[0].target_index,
            )
        )
        winner = group[0]
        winners_by_preset.setdefault(v0_preset, []).append(winner)
        for runner_up_ref, runner_up_cands in group[1:]:
            _record_proposal(runner_up_ref, runner_up_cands, v0_preset, "preset_conflict")

    # Apply winning assignments to result glTF under extensions.VRM.blendShapeMaster.
    assignments_report: list[dict[str, Any]] = []
    newly_assigned_presets: set[str] = set()

    if winners_by_preset:
        extensions = result.setdefault("extensions", {})
        vrm = extensions.setdefault("VRM", {"specVersion": active_mapping.spec_version})
        if "specVersion" not in vrm:
            vrm["specVersion"] = active_mapping.spec_version
        bsm = vrm.setdefault("blendShapeMaster", {})
        groups = bsm.setdefault("blendShapeGroups", [])

        ext_used = result.setdefault("extensionsUsed", [])
        if "VRM" not in ext_used:
            ext_used.append("VRM")

        preset_order = list(active_mapping.vrm0_presets.keys())
        ordered_winning_presets = sorted(
            winners_by_preset.keys(),
            key=lambda name: (
                preset_order.index(name) if name in preset_order else len(preset_order),
                name,
            ),
        )

        for v0_preset in ordered_winning_presets:
            spec = active_mapping.vrm0_presets[v0_preset]
            mesh_winners = sorted(
                winners_by_preset[v0_preset],
                key=lambda item: (item[0].mesh_index, item[0].target_index),
            )
            binds: list[dict[str, Any]] = []
            for ref, cands in mesh_winners:
                top = cands[0]
                binds.append(
                    {
                        "mesh": ref.mesh_index,
                        "index": ref.target_index,
                        "weight": DEFAULT_VRM0_BIND_WEIGHT,
                    }
                )
                assignments_report.append(
                    {
                        "preset": v0_preset,
                        "group_name": spec.name,
                        "vrm1_preset": top.preset,
                        "morph_name": ref.morph_name,
                        "mesh": ref.mesh_index,
                        "mesh_name": ref.mesh_name,
                        "index": ref.target_index,
                        "weight": DEFAULT_VRM0_BIND_WEIGHT,
                        "match_type": top.match_type,
                        "confidence": top.confidence,
                        "matched_pattern": top.matched_pattern,
                        "candidates": [
                            _format_candidate(c, active_mapping) for c in cands
                        ],
                    }
                )

            if v0_preset in empty_stub_indices:
                stub_idx = empty_stub_indices[v0_preset]
                stub_entry = dict(groups[stub_idx])
                stub_entry.setdefault("name", spec.name)
                stub_entry.setdefault("presetName", spec.preset)
                stub_entry["binds"] = binds
                stub_entry.setdefault("materialValues", [])
                stub_entry.setdefault("isBinary", False)
                groups[stub_idx] = stub_entry
            else:
                groups.append(
                    {
                        "name": spec.name,
                        "presetName": spec.preset,
                        "binds": binds,
                        "materialValues": [],
                        "isBinary": False,
                    }
                )
            newly_assigned_presets.add(v0_preset)

    # Build explicit no-correspondence preset tables (VRM 1.0 -> 0.x and 0.x -> 1.0).
    mapped_vrm0_set = set(active_mapping.vrm1_to_vrm0.values())

    unmapped_vrm1_keys: list[str] = []
    for p in active_dict.presets:
        if p not in active_mapping.vrm1_to_vrm0 and p not in unmapped_vrm1_keys:
            unmapped_vrm1_keys.append(p)
    for p in active_mapping.unmapped_vrm1:
        if p not in active_mapping.vrm1_to_vrm0 and p not in unmapped_vrm1_keys:
            unmapped_vrm1_keys.append(p)

    no_correspondence_vrm1_presets: list[dict[str, Any]] = []
    for v1_name in unmapped_vrm1_keys:
        notice = active_mapping.unmapped_vrm1.get(v1_name)
        if notice is not None:
            related_v0 = notice.related_preset
            related_v0_name = (
                active_mapping.vrm0_presets[related_v0].name
                if related_v0 is not None and related_v0 in active_mapping.vrm0_presets
                else None
            )
            reason = notice.reason
            note = notice.note
        else:
            related_v0 = None
            related_v0_name = None
            reason = "unmapped_vrm1_preset"
            note = (
                f"VRM 1.0 preset '{v1_name}' is not mapped in the VRM 0.x "
                "preset mapping table."
            )
        no_correspondence_vrm1_presets.append(
            {
                "vrm1_preset": v1_name,
                "reason": reason,
                "related_vrm0_preset": related_v0,
                "related_vrm0_group_name": related_v0_name,
                "note": note,
                "matched_morph_count": unmapped_vrm1_hit_counts.get(v1_name, 0),
            }
        )

    no_correspondence_vrm0_presets: list[dict[str, Any]] = []
    for v0_name, spec in active_mapping.vrm0_presets.items():
        if v0_name in mapped_vrm0_set:
            continue
        notice = active_mapping.unmapped_vrm0.get(v0_name)
        if notice is not None:
            reason = notice.reason
            related_v1 = notice.related_preset
            note = notice.note
        else:
            reason = "no_vrm1_correspondence"
            related_v1 = None
            note = (
                f"VRM 0.x preset '{spec.name}' has no mapped VRM 1.0 preset "
                "in the VRM 0.x preset mapping table."
            )
        no_correspondence_vrm0_presets.append(
            {
                "vrm0_preset": v0_name,
                "vrm0_group_name": spec.name,
                "reason": reason,
                "related_vrm1_preset": related_v1,
                "note": note,
                "already_assigned_in_input": v0_name in preserved_preset_names,
            }
        )

    assigned_presets_total = preserved_preset_names | newly_assigned_presets
    missing_presets = [
        v0_name
        for v0_name in active_mapping.vrm0_presets
        if v0_name not in assigned_presets_total
    ]
    missing_presets_detail: list[dict[str, Any]] = []
    for v0_name in missing_presets:
        spec = active_mapping.vrm0_presets[v0_name]
        if v0_name not in mapped_vrm0_set:
            notice = active_mapping.unmapped_vrm0.get(v0_name)
            reason = notice.reason if notice is not None else "no_vrm1_correspondence"
            note = notice.note if notice is not None else spec.note
        else:
            reason = "no_matching_morph"
            note = None
        missing_presets_detail.append(
            {
                "preset": v0_name,
                "group_name": spec.name,
                "category": spec.category,
                "reason": reason,
                "note": note,
            }
        )

    # Sort reports deterministically by (mesh, index, morph_name).
    def _ref_sort_key(item: Mapping[str, Any]) -> tuple[int, int, str]:
        return (int(item["mesh"]), int(item["index"]), str(item["morph_name"]))

    proposals_report.sort(key=_ref_sort_key)
    no_correspondence_morphs.sort(key=_ref_sort_key)
    unassigned_report.sort(key=_ref_sort_key)

    preserved_known_count = sum(
        1 for p in preserved_preset_names if p in active_mapping.vrm0_presets
    )

    report: dict[str, Any] = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "target_spec": active_mapping.target_spec,
        "spec_version": active_mapping.spec_version,
        "thresholds": {
            "auto_apply": float(confidence_threshold),
            "proposal": float(proposal_threshold),
        },
        "summary": {
            "total_morphs": len(morph_refs),
            "pre_assigned_morphs": pre_assigned_morph_count,
            "newly_assigned_morphs": len(assignments_report),
            "unassigned_morphs": len(unassigned_report),
            "no_correspondence_morphs": len(no_correspondence_morphs),
            "proposal_count": len(proposals_report),
            "total_presets": len(active_mapping.vrm0_presets),
            "mapped_preset_count": len(mapped_vrm0_set),
            "unmapped_vrm0_preset_count": len(no_correspondence_vrm0_presets),
            "unmapped_vrm1_preset_count": len(no_correspondence_vrm1_presets),
            "preserved_preset_count": len(preserved_preset_names),
            "preserved_standard_preset_count": preserved_known_count,
            "newly_assigned_preset_count": len(newly_assigned_presets),
            "missing_preset_count": len(missing_presets),
        },
        "assignments": assignments_report,
        "preserved_presets": preserved_presets_report,
        "proposals": proposals_report,
        "no_correspondence": {
            "vrm1_presets": no_correspondence_vrm1_presets,
            "vrm0_presets": no_correspondence_vrm0_presets,
            "morphs": no_correspondence_morphs,
        },
        "unassigned_morphs": unassigned_report,
        "missing_presets": missing_presets,
        "missing_presets_detail": missing_presets_detail,
    }

    return result, report


def _same_path(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return a.absolute() == b.absolute()


def dry_run_expressions_v0_file(
    input_path: str | Path,
    output_path: str | Path,
    report_path: str | Path,
    *,
    dictionary_path: str | Path | None = None,
    v0_mapping_path: str | Path | None = None,
    confidence_threshold: float = DEFAULT_AUTO_APPLY_THRESHOLD,
    proposal_threshold: float = DEFAULT_PROPOSAL_THRESHOLD,
    indent: int = 2,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run VRM 0.x expression mapping on a glTF JSON file without modifying input.

    Aborts without writing any output files if validation or loading fails.
    """
    in_path = Path(input_path)
    out_path = Path(output_path)
    rep_path = Path(report_path)
    dict_path = (
        Path(dictionary_path)
        if dictionary_path is not None
        else DEFAULT_DICTIONARY_PATH
    )
    map_path = resolve_v0_mapping_path(v0_mapping_path)

    if _same_path(in_path, out_path):
        raise ExpressionV0MappingError(
            "Refusing to overwrite input file: output_path must differ from input_path."
        )
    if _same_path(in_path, rep_path):
        raise ExpressionV0MappingError(
            "Refusing to overwrite input file: report_path must differ from input_path."
        )
    if _same_path(out_path, rep_path):
        raise ExpressionV0MappingError(
            "output_path and report_path must be distinct files."
        )
    if _same_path(out_path, dict_path) or _same_path(rep_path, dict_path):
        raise ExpressionV0MappingError(
            "Refusing to overwrite the expression dictionary file."
        )
    if _same_path(out_path, map_path) or _same_path(rep_path, map_path):
        raise ExpressionV0MappingError(
            "Refusing to overwrite the VRM 0.x preset mapping file."
        )
    if not _is_valid_int(indent) or indent < 0:
        raise ExpressionV0MappingError(
            f"indent must be a non-negative integer, got {indent!r}."
        )

    try:
        raw_text = in_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ExpressionV0MappingError(
            f"Failed to read input glTF file '{in_path}': {exc}"
        ) from exc

    try:
        gltf = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ExpressionV0MappingError(
            f"Invalid JSON in input glTF file '{in_path}': {exc}"
        ) from exc

    dictionary = load_expression_dictionary(dict_path)
    v0_mapping = load_v0_preset_mapping(map_path)
    converted_gltf, report = map_expressions_v0(
        gltf,
        dictionary=dictionary,
        v0_mapping=v0_mapping,
        confidence_threshold=confidence_threshold,
        proposal_threshold=proposal_threshold,
    )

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
                report,
                indent=indent,
                ensure_ascii=False,
                allow_nan=False,
            )
            + "\n"
        )
    except (TypeError, ValueError) as exc:
        raise ExpressionV0MappingError(
            f"Failed to serialize VRM 0.x expression mapping output to JSON: {exc}"
        ) from exc

    out_path.parent.mkdir(parents=True, exist_ok=True)
    rep_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(converted_text, encoding="utf-8")
    rep_path.write_text(report_text, encoding="utf-8")

    return converted_gltf, report


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="convert_expressions_v0.py",
        description=(
            "Automatically map glTF morph target names to VRM 0.x "
            "BlendShapeMaster presets by reusing the VRM 1.0 expression "
            "dictionary and an external VRM 0.x preset mapping table. Writes "
            "converted glTF JSON and a mapping report JSON to separate files "
            "without modifying the input file."
        ),
    )
    parser.add_argument(
        "input",
        help="Path to the input glTF JSON file.",
    )
    parser.add_argument(
        "-d",
        "--dictionary",
        default=None,
        help=(
            "Path to the VRM 1.0 expression preset dictionary JSON "
            "(default: rules/expression_presets.json)."
        ),
    )
    parser.add_argument(
        "-m",
        "--v0-mapping",
        default=None,
        help=(
            "Path to the VRM 1.0 -> VRM 0.x preset mapping table JSON "
            "(default: rules/expression_presets_v0.json)."
        ),
    )
    parser.add_argument(
        "-o",
        "--output",
        default=None,
        help=(
            "Output path for the converted glTF JSON "
            "(default: <input_dir>/<input_stem>.expressions_v0.json)."
        ),
    )
    parser.add_argument(
        "--report",
        default=None,
        help=(
            "Output path for the mapping report JSON "
            "(default: <input_dir>/<input_stem>.expressions_v0_report.json)."
        ),
    )
    parser.add_argument(
        "--threshold",
        type=float,
        default=DEFAULT_AUTO_APPLY_THRESHOLD,
        help=(
            f"Confidence threshold for auto-applying preset mappings "
            f"(default: {DEFAULT_AUTO_APPLY_THRESHOLD})."
        ),
    )
    parser.add_argument(
        "--proposal-threshold",
        type=float,
        default=DEFAULT_PROPOSAL_THRESHOLD,
        help=(
            f"Minimum confidence for reporting non-applied proposals "
            f"(default: {DEFAULT_PROPOSAL_THRESHOLD})."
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
        else in_path.with_name(f"{in_path.stem}.expressions_v0.json")
    )
    rep_path = (
        Path(args.report)
        if args.report is not None
        else in_path.with_name(f"{in_path.stem}.expressions_v0_report.json")
    )

    try:
        _, report = dry_run_expressions_v0_file(
            input_path=in_path,
            output_path=out_path,
            report_path=rep_path,
            dictionary_path=args.dictionary,
            v0_mapping_path=args.v0_mapping,
            confidence_threshold=args.threshold,
            proposal_threshold=args.proposal_threshold,
            indent=args.indent,
        )
    except (
        ExpressionV0MappingError,
        V0PresetMappingError,
        ExpressionDictionaryError,
        OSError,
    ) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    s = report["summary"]
    print(
        f"VRM 0.x expression mapping complete: "
        f"{s['newly_assigned_preset_count']} preset(s) newly assigned "
        f"({s['preserved_preset_count']} preserved, {s['missing_preset_count']} missing), "
        f"{s['newly_assigned_morphs']}/{s['total_morphs']} morph(s) newly bound "
        f"({s['proposal_count']} proposal(s), "
        f"{s['no_correspondence_morphs']} no-correspondence, "
        f"{s['unassigned_morphs']} unassigned)."
    )
    print(f"Converted JSON: {out_path}")
    print(f"Mapping report: {rep_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
