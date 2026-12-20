"""Post-conversion reference integrity verifier for glTF / VRM JSON dicts.

Read-only QA verification layer for ``vrm-convert`` / Himorogi conversion
outputs. Inspects a glTF 2.0 JSON dictionary (``dict``) produced by conversion
stages (twist, expressions, MToon, annotate, SpringBone, skirt collider,
version conversion, etc.) and verifies that reference indices point to existing
targets, returning per-item OK / issue results with concrete numeric evidence
and exact JSON paths.

Scope boundaries:
- Read-only: never mutates the input dictionary and never auto-repairs broken
  references.
- Separate from ``vrm_lint.py``: leaves quality/threshold diagnostics (polygon
  counts, texture sizing/NPOT/format skew, missing expression presets, unused
  morphs/nodes/materials, meta license/restrictiveness, etc.) to ``vrm_lint``.
- Focuses strictly on reference integrity that conversion steps can break:
  * ``VRMC_springBone`` (and VRM 0.x ``VRM.secondaryAnimation``) collider
    nodes, collider group references, and spring joint / center nodes.
  * ``VRMC_node_constraint`` source / target node references, self-references,
    and circular dependencies.
  * ``VRMC_vrm.expressions`` (and fallback ``VRMC_expressions`` / VRM 0.x
    ``VRM.blendShapeMaster``) morph target binds (node -> mesh -> morph target
    index) and material / texture transform binds.
  * ``skins`` joints, skeleton, inverseBindMatrices accessors, and node skin
    references.
  * ``VRMC_vrm`` / ``VRM`` humanoid, firstPerson, and meta index references.
  * ``VRMC_materials_mtoon`` and material extension texture references.
  * General extension reference index range checks across all ``extensions``.
  * Core glTF cross-references (scenes, node children/meshes, primitives,
    textures, images, accessors, bufferViews, animations).

Python standard library only; no network access.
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

import glb_io

REPORT_SCHEMA_VERSION = 1

EXIT_OK = 0
EXIT_INPUT_ERROR = 1
EXIT_VERIFICATION_FAILED = 2

CATEGORY_ORDER: tuple[str, ...] = (
    "spring_bone",
    "node_constraint",
    "expressions",
    "skins",
    "extensions",
    "gltf",
)

CHECK_IDS: tuple[str, ...] = (
    "spring_bone.collider_nodes",
    "spring_bone.collider_group_refs",
    "spring_bone.joint_nodes",
    "node_constraint.references",
    "expressions.morph_target_binds",
    "expressions.material_and_texture_binds",
    "skins.joints_and_refs",
    "extensions.vrm_humanoid_and_first_person",
    "extensions.material_textures",
    "extensions.general_index_ranges",
    "gltf.core_references",
)

_TOP_LEVEL_OBJECT_ARRAY_KEYS: tuple[str, ...] = (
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
    "cameras",
)

_MTOON_TEXTURE_KEYS: tuple[str, ...] = (
    "shadeMultiplyTexture",
    "shadingShiftTexture",
    "matcapTexture",
    "rimMultiplyTexture",
    "outlineWidthMultiplyTexture",
    "uvAnimationMaskTexture",
)

_CONSTRAINT_TYPES: tuple[str, ...] = ("roll", "aim", "rotation")

_DEDICATED_TOP_LEVEL_EXTENSIONS: frozenset[str] = frozenset(
    {
        "VRMC_vrm",
        "VRMC_springBone",
        "VRMC_springBone_extended_collider",
        "VRMC_node_constraint",
        "VRMC_expressions",
        "VRM",
        "KHR_lights_punctual",
        "KHR_materials_variants",
    }
)

_DEDICATED_NODE_EXTENSIONS: frozenset[str] = frozenset(
    {
        "VRMC_node_constraint",
        "KHR_lights_punctual",
    }
)

_DEDICATED_MATERIAL_EXTENSIONS: frozenset[str] = frozenset(
    {
        "VRMC_materials_mtoon",
    }
)

_DEDICATED_TEXTURE_EXTENSIONS: frozenset[str] = frozenset(
    {
        "EXT_texture_webp",
        "KHR_texture_basisu",
    }
)

_DEDICATED_PRIMITIVE_EXTENSIONS: frozenset[str] = frozenset(
    {
        "KHR_draco_mesh_compression",
        "KHR_materials_variants",
    }
)

_GENERIC_SINGULAR_KEY_TO_COLLECTION: dict[str, str] = {
    "node": "nodes",
    "mesh": "meshes",
    "material": "materials",
    "texture": "textures",
    "image": "images",
    "skin": "skins",
    "accessor": "accessors",
    "bufferView": "bufferViews",
    "buffer": "buffers",
    "sampler": "samplers",
    "camera": "cameras",
    "scene": "scenes",
}

_GENERIC_PLURAL_KEY_TO_COLLECTION: dict[str, str] = {
    "nodes": "nodes",
    "meshes": "meshes",
    "materials": "materials",
    "textures": "textures",
    "images": "images",
    "skins": "skins",
    "accessors": "accessors",
    "bufferViews": "bufferViews",
    "buffers": "buffers",
    "samplers": "samplers",
    "cameras": "cameras",
    "scenes": "scenes",
}


class VerifyError(ValueError):
    """Base exception for vrm_output_verify failures."""


class VerifyInputError(VerifyError):
    """Raised when the input glTF JSON or CLI parameters are malformed."""


def _is_int(value: Any) -> bool:
    """Return True if value is a Python int and not a bool."""
    return isinstance(value, int) and not isinstance(value, bool)


def _json_safe(value: Any) -> Any:
    """Return a JSON-serializable, detached copy of ``value``."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return repr(value)


def _format_range(upper: int) -> str:
    return f"[0, {upper})"


def _make_broken_ref(
    path: str,
    ref_type: str,
    value: Any,
    reason: str,
    *,
    expected_range: str | None = None,
) -> dict[str, Any]:
    return {
        "path": path,
        "ref_type": ref_type,
        "value": _json_safe(value),
        "expected_range": expected_range,
        "reason": reason,
    }


def _check_index(
    value: Any,
    upper: int,
    *,
    path: str,
    ref_type: str,
    broken_refs: list[dict[str, Any]],
    allow_minus_one: bool = False,
) -> int | None:
    """Validate an index value against ``[0, upper)`` and record any failure."""
    if not _is_int(value):
        broken_refs.append(
            _make_broken_ref(
                path,
                ref_type,
                value,
                f"Expected integer {ref_type} index, got {type(value).__name__}.",
                expected_range=_format_range(upper),
            )
        )
        return None
    idx = int(value)
    if allow_minus_one and idx == -1:
        return None
    if idx < 0 or idx >= upper:
        broken_refs.append(
            _make_broken_ref(
                path,
                ref_type,
                idx,
                f"{ref_type} index {idx} is out of range {_format_range(upper)}.",
                expected_range=_format_range(upper),
            )
        )
        return None
    return idx


def _make_check(
    check_id: str,
    category: str,
    title: str,
    broken_refs: list[dict[str, Any]],
    evidence: dict[str, Any],
    *,
    ok_message: str,
    issue_message: str,
) -> dict[str, Any]:
    status = "issue" if broken_refs else "ok"
    ev = dict(evidence)
    ev["broken_count"] = len(broken_refs)
    ev["broken_refs"] = list(broken_refs)
    return {
        "id": check_id,
        "category": category,
        "title": title,
        "status": status,
        "message": issue_message if broken_refs else ok_message,
        "evidence": ev,
    }


def _detect_vrm_version(gltf: Mapping[str, Any]) -> str:
    exts = gltf.get("extensions")
    if not isinstance(exts, Mapping):
        exts = {}
    has_v1 = isinstance(exts.get("VRMC_vrm"), Mapping) or isinstance(
        exts.get("VRMC_springBone"), Mapping
    )
    has_v0 = isinstance(exts.get("VRM"), Mapping)
    if has_v1 and has_v0:
        return "1.0+0.x"
    if has_v1:
        return "1.0"
    if has_v0:
        return "0.x"
    for node in gltf.get("nodes", []):
        n_exts = node.get("extensions")
        if isinstance(n_exts, Mapping) and "VRMC_node_constraint" in n_exts:
            return "1.0"
    for mat in gltf.get("materials", []):
        m_exts = mat.get("extensions")
        if isinstance(m_exts, Mapping) and "VRMC_materials_mtoon" in m_exts:
            return "1.0"
    return "none"


def validate_gltf_structure(gltf: Any) -> None:
    """Validate structural preconditions of a glTF 2.0 JSON dict without mutating it."""
    if not isinstance(gltf, Mapping):
        raise VerifyInputError(
            f"Invalid glTF input: expected a JSON object (dict), got {type(gltf).__name__}."
        )

    if "asset" not in gltf or not isinstance(gltf["asset"], Mapping):
        raise VerifyInputError(
            "Invalid glTF input: missing or non-object required top-level key 'asset'."
        )
    version = gltf["asset"].get("version")
    if not isinstance(version, str) or not version.strip():
        raise VerifyInputError(
            "Invalid glTF input: missing or invalid required string 'asset.version'."
        )
    if not version.strip().startswith("2."):
        raise VerifyInputError(
            f"Invalid glTF input: unsupported glTF 'asset.version' {version!r} (expected 2.x)."
        )

    for key in _TOP_LEVEL_OBJECT_ARRAY_KEYS:
        if key in gltf:
            val = gltf[key]
            if not isinstance(val, list):
                raise VerifyInputError(
                    f"Invalid glTF input: top-level '{key}' must be a list, got {type(val).__name__}."
                )
            for idx, elem in enumerate(val):
                if not isinstance(elem, Mapping):
                    raise VerifyInputError(
                        f"Invalid glTF input: '{key}[{idx}]' must be an object (dict), "
                        f"got {type(elem).__name__}."
                    )

    if "extensions" in gltf and not isinstance(gltf["extensions"], Mapping):
        raise VerifyInputError(
            f"Invalid glTF input: top-level 'extensions' must be an object (dict), "
            f"got {type(gltf['extensions']).__name__}."
        )

    for ext_list_key in ("extensionsUsed", "extensionsRequired"):
        if ext_list_key in gltf:
            el = gltf[ext_list_key]
            if not isinstance(el, list) or not all(isinstance(x, str) for x in el):
                raise VerifyInputError(
                    f"Invalid glTF input: top-level '{ext_list_key}' must be a list of strings."
                )


def _collection_counts(gltf: Mapping[str, Any]) -> dict[str, int]:
    return {
        key: len(gltf[key]) if key in gltf and isinstance(gltf[key], list) else 0
        for key in _TOP_LEVEL_OBJECT_ARRAY_KEYS
    }


def _mesh_morph_target_count(mesh: Mapping[str, Any]) -> int:
    """Determine the valid morph target count for a glTF mesh."""
    primitives = mesh.get("primitives")
    if isinstance(primitives, list):
        prim_target_counts = [
            len(p["targets"])
            for p in primitives
            if isinstance(p, Mapping) and isinstance(p.get("targets"), list)
        ]
        if prim_target_counts:
            return max(prim_target_counts)

    extras = mesh.get("extras")
    if isinstance(extras, Mapping) and isinstance(extras.get("targetNames"), list):
        return len(extras["targetNames"])

    if isinstance(primitives, list):
        for p in primitives:
            if isinstance(p, Mapping):
                p_extras = p.get("extras")
                if isinstance(p_extras, Mapping) and isinstance(
                    p_extras.get("targetNames"), list
                ):
                    return len(p_extras["targetNames"])

    weights = mesh.get("weights")
    if isinstance(weights, list):
        return len(weights)

    return 0


# ---------------------------------------------------------------------------
# 1-3. SpringBone checks (VRMC_springBone + VRM 0.x secondaryAnimation)
# ---------------------------------------------------------------------------


def _check_spring_bone(
    gltf: Mapping[str, Any], counts: Mapping[str, int]
) -> list[dict[str, Any]]:
    node_count = counts["nodes"]
    exts = gltf.get("extensions") if isinstance(gltf.get("extensions"), Mapping) else {}

    collider_node_broken: list[dict[str, Any]] = []
    collider_group_broken: list[dict[str, Any]] = []
    joint_node_broken: list[dict[str, Any]] = []

    vrm1_colliders_checked = 0
    vrm0_collider_groups_checked = 0
    ext_colliders_checked = 0

    vrm1_collider_count = 0
    vrm1_collider_group_count = 0
    vrm0_collider_group_count = 0
    cg_refs_checked = 0

    vrm1_springs_checked = 0
    vrm1_joints_checked = 0
    vrm1_centers_checked = 0
    vrm0_bone_groups_checked = 0
    vrm0_bones_checked = 0
    vrm0_centers_checked = 0

    if "VRMC_springBone" in exts:
        sb = exts["VRMC_springBone"]
        if not isinstance(sb, Mapping):
            err = _make_broken_ref(
                "extensions.VRMC_springBone",
                "structure",
                sb,
                f"extensions.VRMC_springBone must be an object, got {type(sb).__name__}.",
            )
            collider_node_broken.append(err)
            collider_group_broken.append(copy.deepcopy(err))
            joint_node_broken.append(copy.deepcopy(err))
        else:
            colliders_raw = sb.get("colliders")
            if colliders_raw is not None:
                if not isinstance(colliders_raw, list):
                    collider_node_broken.append(
                        _make_broken_ref(
                            "extensions.VRMC_springBone.colliders",
                            "structure",
                            colliders_raw,
                            "VRMC_springBone.colliders must be a list.",
                        )
                    )
                else:
                    vrm1_collider_count = len(colliders_raw)
                    for c_idx, col in enumerate(colliders_raw):
                        c_path = f"extensions.VRMC_springBone.colliders[{c_idx}]"
                        vrm1_colliders_checked += 1
                        if not isinstance(col, Mapping):
                            collider_node_broken.append(
                                _make_broken_ref(
                                    c_path,
                                    "structure",
                                    col,
                                    "SpringBone collider entry must be an object.",
                                )
                            )
                            continue
                        if "node" not in col:
                            collider_node_broken.append(
                                _make_broken_ref(
                                    f"{c_path}.node",
                                    "node",
                                    None,
                                    "SpringBone collider is missing required 'node' index.",
                                    expected_range=_format_range(node_count),
                                )
                            )
                        else:
                            _check_index(
                                col["node"],
                                node_count,
                                path=f"{c_path}.node",
                                ref_type="node",
                                broken_refs=collider_node_broken,
                            )

            cgroups_raw = sb.get("colliderGroups")
            if cgroups_raw is not None:
                if not isinstance(cgroups_raw, list):
                    collider_group_broken.append(
                        _make_broken_ref(
                            "extensions.VRMC_springBone.colliderGroups",
                            "structure",
                            cgroups_raw,
                            "VRMC_springBone.colliderGroups must be a list.",
                        )
                    )
                else:
                    vrm1_collider_group_count = len(cgroups_raw)
                    for cg_idx, cg in enumerate(cgroups_raw):
                        cg_path = f"extensions.VRMC_springBone.colliderGroups[{cg_idx}]"
                        if not isinstance(cg, Mapping):
                            cg_refs_checked += 1
                            collider_group_broken.append(
                                _make_broken_ref(
                                    cg_path,
                                    "structure",
                                    cg,
                                    "SpringBone colliderGroup entry must be an object.",
                                )
                            )
                            continue
                        cg_cols = cg.get("colliders")
                        if cg_cols is not None:
                            if not isinstance(cg_cols, list):
                                cg_refs_checked += 1
                                collider_group_broken.append(
                                    _make_broken_ref(
                                        f"{cg_path}.colliders",
                                        "structure",
                                        cg_cols,
                                        "colliderGroup.colliders must be a list of collider indices.",
                                    )
                                )
                            else:
                                for pos, col_ref in enumerate(cg_cols):
                                    cg_refs_checked += 1
                                    _check_index(
                                        col_ref,
                                        vrm1_collider_count,
                                        path=f"{cg_path}.colliders[{pos}]",
                                        ref_type="collider",
                                        broken_refs=collider_group_broken,
                                    )

            springs_raw = sb.get("springs")
            if springs_raw is not None:
                if not isinstance(springs_raw, list):
                    joint_node_broken.append(
                        _make_broken_ref(
                            "extensions.VRMC_springBone.springs",
                            "structure",
                            springs_raw,
                            "VRMC_springBone.springs must be a list.",
                        )
                    )
                else:
                    for sp_idx, sp in enumerate(springs_raw):
                        sp_path = f"extensions.VRMC_springBone.springs[{sp_idx}]"
                        vrm1_springs_checked += 1
                        if not isinstance(sp, Mapping):
                            joint_node_broken.append(
                                _make_broken_ref(
                                    sp_path,
                                    "structure",
                                    sp,
                                    "SpringBone spring entry must be an object.",
                                )
                            )
                            continue

                        joints_raw = sp.get("joints")
                        if joints_raw is None:
                            joint_node_broken.append(
                                _make_broken_ref(
                                    f"{sp_path}.joints",
                                    "structure",
                                    None,
                                    "SpringBone spring is missing required 'joints' list.",
                                )
                            )
                        elif not isinstance(joints_raw, list):
                            joint_node_broken.append(
                                _make_broken_ref(
                                    f"{sp_path}.joints",
                                    "structure",
                                    joints_raw,
                                    "SpringBone spring 'joints' must be a list.",
                                )
                            )
                        else:
                            for j_idx, jt in enumerate(joints_raw):
                                j_path = f"{sp_path}.joints[{j_idx}]"
                                vrm1_joints_checked += 1
                                if not isinstance(jt, Mapping):
                                    joint_node_broken.append(
                                        _make_broken_ref(
                                            j_path,
                                            "structure",
                                            jt,
                                            "SpringBone joint entry must be an object.",
                                        )
                                    )
                                    continue
                                if "node" not in jt:
                                    joint_node_broken.append(
                                        _make_broken_ref(
                                            f"{j_path}.node",
                                            "node",
                                            None,
                                            "SpringBone joint is missing required 'node' index.",
                                            expected_range=_format_range(node_count),
                                        )
                                    )
                                else:
                                    _check_index(
                                        jt["node"],
                                        node_count,
                                        path=f"{j_path}.node",
                                        ref_type="node",
                                        broken_refs=joint_node_broken,
                                    )

                        if "center" in sp and sp["center"] is not None:
                            vrm1_centers_checked += 1
                            _check_index(
                                sp["center"],
                                node_count,
                                path=f"{sp_path}.center",
                                ref_type="node",
                                broken_refs=joint_node_broken,
                            )

                        sp_cgs = sp.get("colliderGroups")
                        if sp_cgs is not None:
                            if not isinstance(sp_cgs, list):
                                cg_refs_checked += 1
                                collider_group_broken.append(
                                    _make_broken_ref(
                                        f"{sp_path}.colliderGroups",
                                        "structure",
                                        sp_cgs,
                                        "SpringBone spring 'colliderGroups' must be a list.",
                                    )
                                )
                            else:
                                for pos, cg_ref in enumerate(sp_cgs):
                                    cg_refs_checked += 1
                                    _check_index(
                                        cg_ref,
                                        vrm1_collider_group_count,
                                        path=f"{sp_path}.colliderGroups[{pos}]",
                                        ref_type="collider_group",
                                        broken_refs=collider_group_broken,
                                    )
    if "VRMC_springBone_extended_collider" in exts:
        ext_col = exts["VRMC_springBone_extended_collider"]
        if isinstance(ext_col, Mapping) and isinstance(ext_col.get("colliders"), list):
            for idx, col in enumerate(ext_col["colliders"]):
                c_path = f"extensions.VRMC_springBone_extended_collider.colliders[{idx}]"
                ext_colliders_checked += 1
                if isinstance(col, Mapping) and "node" in col:
                    _check_index(
                        col["node"],
                        node_count,
                        path=f"{c_path}.node",
                        ref_type="node",
                        broken_refs=collider_node_broken,
                    )

    vrm0 = exts.get("VRM")
    if isinstance(vrm0, Mapping) and "secondaryAnimation" in vrm0:
        sec = vrm0["secondaryAnimation"]
        if not isinstance(sec, Mapping):
            err = _make_broken_ref(
                "extensions.VRM.secondaryAnimation",
                "structure",
                sec,
                "VRM.secondaryAnimation must be an object.",
            )
            collider_node_broken.append(err)
            collider_group_broken.append(copy.deepcopy(err))
            joint_node_broken.append(copy.deepcopy(err))
        else:
            v0_cgs = sec.get("colliderGroups")
            if v0_cgs is not None:
                if not isinstance(v0_cgs, list):
                    collider_node_broken.append(
                        _make_broken_ref(
                            "extensions.VRM.secondaryAnimation.colliderGroups",
                            "structure",
                            v0_cgs,
                            "VRM.secondaryAnimation.colliderGroups must be a list.",
                        )
                    )
                else:
                    vrm0_collider_group_count = len(v0_cgs)
                    for cg_idx, cg in enumerate(v0_cgs):
                        cg_path = f"extensions.VRM.secondaryAnimation.colliderGroups[{cg_idx}]"
                        vrm0_collider_groups_checked += 1
                        if not isinstance(cg, Mapping):
                            collider_node_broken.append(
                                _make_broken_ref(
                                    cg_path,
                                    "structure",
                                    cg,
                                    "VRM 0.x colliderGroup must be an object.",
                                )
                            )
                            continue
                        if "node" not in cg:
                            collider_node_broken.append(
                                _make_broken_ref(
                                    f"{cg_path}.node",
                                    "node",
                                    None,
                                    "VRM 0.x colliderGroup is missing required 'node' index.",
                                    expected_range=_format_range(node_count),
                                )
                            )
                        else:
                            _check_index(
                                cg["node"],
                                node_count,
                                path=f"{cg_path}.node",
                                ref_type="node",
                                broken_refs=collider_node_broken,
                            )

            v0_bgs = sec.get("boneGroups")
            if v0_bgs is not None:
                if not isinstance(v0_bgs, list):
                    joint_node_broken.append(
                        _make_broken_ref(
                            "extensions.VRM.secondaryAnimation.boneGroups",
                            "structure",
                            v0_bgs,
                            "VRM.secondaryAnimation.boneGroups must be a list.",
                        )
                    )
                else:
                    for bg_idx, bg in enumerate(v0_bgs):
                        bg_path = f"extensions.VRM.secondaryAnimation.boneGroups[{bg_idx}]"
                        vrm0_bone_groups_checked += 1
                        if not isinstance(bg, Mapping):
                            joint_node_broken.append(
                                _make_broken_ref(
                                    bg_path,
                                    "structure",
                                    bg,
                                    "VRM 0.x boneGroup must be an object.",
                                )
                            )
                            continue
                        bones = bg.get("bones")
                        if bones is not None:
                            if not isinstance(bones, list):
                                joint_node_broken.append(
                                    _make_broken_ref(
                                        f"{bg_path}.bones",
                                        "structure",
                                        bones,
                                        "VRM 0.x boneGroup.bones must be a list.",
                                    )
                                )
                            else:
                                for b_pos, b_ref in enumerate(bones):
                                    vrm0_bones_checked += 1
                                    _check_index(
                                        b_ref,
                                        node_count,
                                        path=f"{bg_path}.bones[{b_pos}]",
                                        ref_type="node",
                                        broken_refs=joint_node_broken,
                                    )
                        if "center" in bg and bg["center"] is not None:
                            vrm0_centers_checked += 1
                            _check_index(
                                bg["center"],
                                node_count,
                                path=f"{bg_path}.center",
                                ref_type="node",
                                broken_refs=joint_node_broken,
                                allow_minus_one=True,
                            )
                        bg_cgs = bg.get("colliderGroups")
                        if bg_cgs is not None:
                            if not isinstance(bg_cgs, list):
                                cg_refs_checked += 1
                                collider_group_broken.append(
                                    _make_broken_ref(
                                        f"{bg_path}.colliderGroups",
                                        "structure",
                                        bg_cgs,
                                        "VRM 0.x boneGroup.colliderGroups must be a list.",
                                    )
                                )
                            else:
                                for pos, cg_ref in enumerate(bg_cgs):
                                    cg_refs_checked += 1
                                    _check_index(
                                        cg_ref,
                                        vrm0_collider_group_count,
                                        path=f"{bg_path}.colliderGroups[{pos}]",
                                        ref_type="collider_group",
                                        broken_refs=collider_group_broken,
                                    )

    total_collider_node_refs = (
        vrm1_colliders_checked + vrm0_collider_groups_checked + ext_colliders_checked
    )
    total_joint_refs = (
        vrm1_joints_checked
        + vrm1_centers_checked
        + vrm0_bones_checked
        + vrm0_centers_checked
    )

    return [
        _make_check(
            "spring_bone.collider_nodes",
            "spring_bone",
            "SpringBone collider node references",
            collider_node_broken,
            {
                "node_count": node_count,
                "vrm1_colliders_checked": vrm1_colliders_checked,
                "vrm0_collider_groups_checked": vrm0_collider_groups_checked,
                "extended_colliders_checked": ext_colliders_checked,
                "total_refs_checked": total_collider_node_refs,
            },
            ok_message=(
                f"All {total_collider_node_refs} SpringBone collider node reference(s) "
                f"are within nodes [0, {node_count})."
            ),
            issue_message=(
                f"Detected {len(collider_node_broken)} broken SpringBone collider node "
                f"reference(s) out of {total_collider_node_refs} checked."
            ),
        ),
        _make_check(
            "spring_bone.collider_group_refs",
            "spring_bone",
            "SpringBone colliderGroup and collider index references",
            collider_group_broken,
            {
                "vrm1_collider_count": vrm1_collider_count,
                "vrm1_collider_group_count": vrm1_collider_group_count,
                "vrm0_collider_group_count": vrm0_collider_group_count,
                "total_refs_checked": cg_refs_checked,
            },
            ok_message=(
                f"All {cg_refs_checked} SpringBone colliderGroup/collider reference(s) "
                f"are valid."
            ),
            issue_message=(
                f"Detected {len(collider_group_broken)} broken SpringBone colliderGroup/collider "
                f"reference(s) out of {cg_refs_checked} checked."
            ),
        ),
        _make_check(
            "spring_bone.joint_nodes",
            "spring_bone",
            "SpringBone spring joint and center node references",
            joint_node_broken,
            {
                "node_count": node_count,
                "vrm1_springs_checked": vrm1_springs_checked,
                "vrm1_joints_checked": vrm1_joints_checked,
                "vrm1_centers_checked": vrm1_centers_checked,
                "vrm0_bone_groups_checked": vrm0_bone_groups_checked,
                "vrm0_bones_checked": vrm0_bones_checked,
                "vrm0_centers_checked": vrm0_centers_checked,
                "total_refs_checked": total_joint_refs,
            },
            ok_message=(
                f"All {total_joint_refs} SpringBone joint/center node reference(s) "
                f"are within nodes [0, {node_count})."
            ),
            issue_message=(
                f"Detected {len(joint_node_broken)} broken SpringBone joint/center node "
                f"reference(s) out of {total_joint_refs} checked."
            ),
        ),
    ]


# ---------------------------------------------------------------------------
# 4. VRMC_node_constraint references
# ---------------------------------------------------------------------------


def _find_directed_cycles(edges: Mapping[int, list[int]]) -> list[list[int]]:
    """Find deterministic elementary cycles in a directed graph ``node -> [sources]``."""
    cycles: list[list[int]] = []
    seen_canonical: set[tuple[int, ...]] = set()
    state: dict[int, int] = {}
    stack: list[int] = []
    stack_pos: dict[int, int] = {}

    for start in sorted(edges.keys()):
        if state.get(start, 0) != 0:
            continue

        def dfs(u: int) -> None:
            state[u] = 1
            stack_pos[u] = len(stack)
            stack.append(u)
            for v in edges.get(u, []):
                if v == u:
                    continue
                v_state = state.get(v, 0)
                if v_state == 1:
                    cyc = stack[stack_pos[v] :]
                    min_i = min(range(len(cyc)), key=lambda i: cyc[i])
                    canon = tuple(cyc[min_i:] + cyc[:min_i])
                    if canon not in seen_canonical:
                        seen_canonical.add(canon)
                        cycles.append(list(canon) + [canon[0]])
                elif v_state == 0 and v in edges:
                    dfs(v)
            stack.pop()
            stack_pos.pop(u, None)
            state[u] = 2

        dfs(start)

    return cycles


def _check_node_constraints(
    gltf: Mapping[str, Any], counts: Mapping[str, int]
) -> dict[str, Any]:
    node_count = counts["nodes"]
    nodes = gltf.get("nodes", [])
    broken_refs: list[dict[str, Any]] = []

    constraints_checked = 0
    source_refs_checked = 0
    explicit_target_refs_checked = 0
    self_reference_count = 0
    dep_edges: dict[int, list[int]] = {}

    def _validate_constraint_payload(
        payload: Any,
        base_path: str,
        implicit_target: int | None,
    ) -> None:
        nonlocal constraints_checked, source_refs_checked
        nonlocal explicit_target_refs_checked, self_reference_count

        constraints_checked += 1
        if not isinstance(payload, Mapping):
            broken_refs.append(
                _make_broken_ref(
                    base_path,
                    "structure",
                    payload,
                    f"VRMC_node_constraint must be an object, got {type(payload).__name__}.",
                )
            )
            return

        eff_target = implicit_target
        if "target" in payload and payload["target"] is not None:
            explicit_target_refs_checked += 1
            t_idx = _check_index(
                payload["target"],
                node_count,
                path=f"{base_path}.target",
                ref_type="node",
                broken_refs=broken_refs,
            )
            if t_idx is not None:
                eff_target = t_idx

        constraint = payload.get("constraint")
        if constraint is None and any(k in payload for k in ("source", "roll", "aim", "rotation")):
            constraint = payload
            c_path = base_path
        else:
            c_path = f"{base_path}.constraint"

        if not isinstance(constraint, Mapping):
            broken_refs.append(
                _make_broken_ref(
                    c_path,
                    "structure",
                    constraint,
                    "VRMC_node_constraint.constraint must be an object.",
                )
            )
            return

        if "target" in constraint and constraint["target"] is not None and c_path != base_path:
            explicit_target_refs_checked += 1
            t_idx = _check_index(
                constraint["target"],
                node_count,
                path=f"{c_path}.target",
                ref_type="node",
                broken_refs=broken_refs,
            )
            if t_idx is not None:
                eff_target = t_idx

        found_typed = False
        for c_type in _CONSTRAINT_TYPES:
            if c_type not in constraint or constraint[c_type] is None:
                continue
            found_typed = True
            spec = constraint[c_type]
            t_path = f"{c_path}.{c_type}"
            if not isinstance(spec, Mapping):
                broken_refs.append(
                    _make_broken_ref(
                        t_path,
                        "structure",
                        spec,
                        f"VRMC_node_constraint {c_type} constraint must be an object.",
                    )
                )
                continue

            local_target = eff_target
            if "target" in spec and spec["target"] is not None:
                explicit_target_refs_checked += 1
                lt = _check_index(
                    spec["target"],
                    node_count,
                    path=f"{t_path}.target",
                    ref_type="node",
                    broken_refs=broken_refs,
                )
                if lt is not None:
                    local_target = lt

            source_refs_checked += 1
            if "source" not in spec:
                broken_refs.append(
                    _make_broken_ref(
                        f"{t_path}.source",
                        "node",
                        None,
                        f"VRMC_node_constraint {c_type} is missing required 'source' node index.",
                        expected_range=_format_range(node_count),
                    )
                )
            else:
                src_idx = _check_index(
                    spec["source"],
                    node_count,
                    path=f"{t_path}.source",
                    ref_type="node",
                    broken_refs=broken_refs,
                )
                if src_idx is not None and local_target is not None:
                    if src_idx == local_target:
                        self_reference_count += 1
                        broken_refs.append(
                            _make_broken_ref(
                                f"{t_path}.source",
                                "self_reference",
                                src_idx,
                                f"Constraint on node {local_target} cannot reference itself as source.",
                                expected_range=_format_range(node_count),
                            )
                        )
                    else:
                        dep_edges.setdefault(local_target, []).append(src_idx)

        if not found_typed:
            if "source" in constraint:
                source_refs_checked += 1
                src_idx = _check_index(
                    constraint["source"],
                    node_count,
                    path=f"{c_path}.source",
                    ref_type="node",
                    broken_refs=broken_refs,
                )
                if src_idx is not None and eff_target is not None:
                    if src_idx == eff_target:
                        self_reference_count += 1
                        broken_refs.append(
                            _make_broken_ref(
                                f"{c_path}.source",
                                "self_reference",
                                src_idx,
                                f"Constraint on node {eff_target} cannot reference itself as source.",
                                expected_range=_format_range(node_count),
                            )
                        )
                    else:
                        dep_edges.setdefault(eff_target, []).append(src_idx)
            else:
                broken_refs.append(
                    _make_broken_ref(
                        c_path,
                        "structure",
                        constraint,
                        "VRMC_node_constraint.constraint must define one of 'roll', 'aim', or 'rotation'.",
                    )
                )

    for n_idx, node in enumerate(nodes):
        n_exts = node.get("extensions")
        if not isinstance(n_exts, Mapping):
            continue
        if "VRMC_node_constraint" in n_exts:
            _validate_constraint_payload(
                n_exts["VRMC_node_constraint"],
                f"nodes[{n_idx}].extensions.VRMC_node_constraint",
                implicit_target=n_idx,
            )

    top_exts = gltf.get("extensions")
    if isinstance(top_exts, Mapping) and "VRMC_node_constraint" in top_exts:
        top_nc = top_exts["VRMC_node_constraint"]
        if isinstance(top_nc, Mapping) and isinstance(top_nc.get("constraints"), list):
            for c_idx, entry in enumerate(top_nc["constraints"]):
                _validate_constraint_payload(
                    entry,
                    f"extensions.VRMC_node_constraint.constraints[{c_idx}]",
                    implicit_target=None,
                )
        elif isinstance(top_nc, list):
            for c_idx, entry in enumerate(top_nc):
                _validate_constraint_payload(
                    entry,
                    f"extensions.VRMC_node_constraint[{c_idx}]",
                    implicit_target=None,
                )
        elif isinstance(top_nc, Mapping) and any(
            k in top_nc for k in ("constraint", "source", "target", "roll", "aim", "rotation")
        ):
            _validate_constraint_payload(
                top_nc,
                "extensions.VRMC_node_constraint",
                implicit_target=None,
            )

    cycles = _find_directed_cycles(dep_edges)
    for cyc in cycles:
        chain_str = " -> ".join(str(n) for n in cyc)
        broken_refs.append(
            _make_broken_ref(
                f"nodes[{cyc[0]}].extensions.VRMC_node_constraint",
                "constraint_cycle",
                cyc,
                f"Circular VRMC_node_constraint dependency detected: {chain_str}.",
            )
        )

    total_refs = source_refs_checked + explicit_target_refs_checked
    return _make_check(
        "node_constraint.references",
        "node_constraint",
        "VRMC_node_constraint source and target node references",
        broken_refs,
        {
            "node_count": node_count,
            "constraints_checked": constraints_checked,
            "source_refs_checked": source_refs_checked,
            "explicit_target_refs_checked": explicit_target_refs_checked,
            "self_reference_count": self_reference_count,
            "cycle_count": len(cycles),
            "total_refs_checked": total_refs,
        },
        ok_message=(
            f"All {total_refs} VRMC_node_constraint reference(s) across "
            f"{constraints_checked} constraint(s) are valid and acyclic."
        ),
        issue_message=(
            f"Detected {len(broken_refs)} VRMC_node_constraint reference issue(s) "
            f"across {constraints_checked} constraint(s)."
        ),
    )


# ---------------------------------------------------------------------------
# 5-6. Expression binds (VRMC_vrm.expressions / VRMC_expressions / VRM 0.x)
# ---------------------------------------------------------------------------


def _iter_vrm1_expression_containers(
    gltf: Mapping[str, Any],
) -> list[tuple[str, Any]]:
    exts = gltf.get("extensions")
    if not isinstance(exts, Mapping):
        return []
    containers: list[tuple[str, Any]] = []
    vrm1 = exts.get("VRMC_vrm")
    if isinstance(vrm1, Mapping) and "expressions" in vrm1:
        containers.append(("extensions.VRMC_vrm.expressions", vrm1["expressions"]))
    if "VRMC_expressions" in exts:
        containers.append(("extensions.VRMC_expressions", exts["VRMC_expressions"]))
    return containers


def _check_expressions(
    gltf: Mapping[str, Any], counts: Mapping[str, int]
) -> list[dict[str, Any]]:
    node_count = counts["nodes"]
    mesh_count = counts["meshes"]
    material_count = counts["materials"]
    nodes = gltf.get("nodes", [])
    meshes = gltf.get("meshes", [])
    materials = gltf.get("materials", [])
    material_names = {
        m["name"] for m in materials if isinstance(m.get("name"), str)
    }

    morph_target_counts = [_mesh_morph_target_count(m) for m in meshes]

    morph_broken: list[dict[str, Any]] = []
    mat_broken: list[dict[str, Any]] = []

    vrm1_morph_binds_checked = 0
    vrm0_morph_binds_checked = 0
    mat_color_binds_checked = 0
    tex_transform_binds_checked = 0
    vrm0_material_values_checked = 0

    def _check_vrm1_expr_entry(expr_obj: Any, expr_path: str) -> None:
        nonlocal vrm1_morph_binds_checked, mat_color_binds_checked
        nonlocal tex_transform_binds_checked

        if not isinstance(expr_obj, Mapping):
            morph_broken.append(
                _make_broken_ref(
                    expr_path,
                    "structure",
                    expr_obj,
                    "Expression entry must be an object.",
                )
            )
            return

        if "morphTargetBinds" in expr_obj and expr_obj["morphTargetBinds"] is not None:
            mtbs = expr_obj["morphTargetBinds"]
            if not isinstance(mtbs, list):
                morph_broken.append(
                    _make_broken_ref(
                        f"{expr_path}.morphTargetBinds",
                        "structure",
                        mtbs,
                        "morphTargetBinds must be a list.",
                    )
                )
            else:
                for b_idx, bind in enumerate(mtbs):
                    b_path = f"{expr_path}.morphTargetBinds[{b_idx}]"
                    vrm1_morph_binds_checked += 1
                    if not isinstance(bind, Mapping):
                        morph_broken.append(
                            _make_broken_ref(
                                b_path,
                                "structure",
                                bind,
                                "morphTargetBind entry must be an object.",
                            )
                        )
                        continue

                    resolved_mesh: int | None = None
                    if "node" not in bind:
                        morph_broken.append(
                            _make_broken_ref(
                                f"{b_path}.node",
                                "node",
                                None,
                                "morphTargetBind is missing required 'node' index.",
                                expected_range=_format_range(node_count),
                            )
                        )
                    else:
                        n_idx = _check_index(
                            bind["node"],
                            node_count,
                            path=f"{b_path}.node",
                            ref_type="node",
                            broken_refs=morph_broken,
                        )
                        if n_idx is not None:
                            node_obj = nodes[n_idx]
                            if "mesh" not in node_obj or node_obj["mesh"] is None:
                                morph_broken.append(
                                    _make_broken_ref(
                                        f"{b_path}.node",
                                        "mesh",
                                        n_idx,
                                        f"Referenced nodes[{n_idx}] has no 'mesh' attached.",
                                        expected_range=_format_range(mesh_count),
                                    )
                                )
                            else:
                                resolved_mesh = _check_index(
                                    node_obj["mesh"],
                                    mesh_count,
                                    path=f"{b_path}.node->nodes[{n_idx}].mesh",
                                    ref_type="mesh",
                                    broken_refs=morph_broken,
                                )

                    if "mesh" in bind and bind["mesh"] is not None:
                        explicit_mesh = _check_index(
                            bind["mesh"],
                            mesh_count,
                            path=f"{b_path}.mesh",
                            ref_type="mesh",
                            broken_refs=morph_broken,
                        )
                        if (
                            explicit_mesh is not None
                            and resolved_mesh is not None
                            and explicit_mesh != resolved_mesh
                        ):
                            morph_broken.append(
                                _make_broken_ref(
                                    f"{b_path}.mesh",
                                    "mesh",
                                    explicit_mesh,
                                    (
                                        f"morphTargetBind explicit mesh={explicit_mesh} "
                                        f"disagrees with nodes[{bind['node']}].mesh={resolved_mesh}."
                                    ),
                                    expected_range=_format_range(mesh_count),
                                )
                            )
                        if resolved_mesh is None:
                            resolved_mesh = explicit_mesh

                    if "index" not in bind:
                        morph_broken.append(
                            _make_broken_ref(
                                f"{b_path}.index",
                                "morph_target",
                                None,
                                "morphTargetBind is missing required morph target 'index'.",
                                expected_range=(
                                    _format_range(morph_target_counts[resolved_mesh])
                                    if resolved_mesh is not None
                                    else None
                                ),
                            )
                        )
                    elif resolved_mesh is not None:
                        _check_index(
                            bind["index"],
                            morph_target_counts[resolved_mesh],
                            path=f"{b_path}.index",
                            ref_type="morph_target",
                            broken_refs=morph_broken,
                        )
                    elif not _is_int(bind["index"]) or int(bind["index"]) < 0:
                        morph_broken.append(
                            _make_broken_ref(
                                f"{b_path}.index",
                                "morph_target",
                                bind["index"],
                                "morphTargetBind 'index' must be a non-negative integer.",
                            )
                        )

        if "materialColorBinds" in expr_obj and expr_obj["materialColorBinds"] is not None:
            mcbs = expr_obj["materialColorBinds"]
            if not isinstance(mcbs, list):
                mat_broken.append(
                    _make_broken_ref(
                        f"{expr_path}.materialColorBinds",
                        "structure",
                        mcbs,
                        "materialColorBinds must be a list.",
                    )
                )
            else:
                for b_idx, mcb in enumerate(mcbs):
                    b_path = f"{expr_path}.materialColorBinds[{b_idx}]"
                    mat_color_binds_checked += 1
                    if not isinstance(mcb, Mapping):
                        mat_broken.append(
                            _make_broken_ref(
                                b_path,
                                "structure",
                                mcb,
                                "materialColorBind entry must be an object.",
                            )
                        )
                        continue
                    if "material" not in mcb:
                        mat_broken.append(
                            _make_broken_ref(
                                f"{b_path}.material",
                                "material",
                                None,
                                "materialColorBind is missing required 'material' index.",
                                expected_range=_format_range(material_count),
                            )
                        )
                    else:
                        _check_index(
                            mcb["material"],
                            material_count,
                            path=f"{b_path}.material",
                            ref_type="material",
                            broken_refs=mat_broken,
                        )

        if (
            "textureTransformBinds" in expr_obj
            and expr_obj["textureTransformBinds"] is not None
        ):
            ttbs = expr_obj["textureTransformBinds"]
            if not isinstance(ttbs, list):
                mat_broken.append(
                    _make_broken_ref(
                        f"{expr_path}.textureTransformBinds",
                        "structure",
                        ttbs,
                        "textureTransformBinds must be a list.",
                    )
                )
            else:
                for b_idx, ttb in enumerate(ttbs):
                    b_path = f"{expr_path}.textureTransformBinds[{b_idx}]"
                    tex_transform_binds_checked += 1
                    if not isinstance(ttb, Mapping):
                        mat_broken.append(
                            _make_broken_ref(
                                b_path,
                                "structure",
                                ttb,
                                "textureTransformBind entry must be an object.",
                            )
                        )
                        continue
                    if "material" not in ttb:
                        mat_broken.append(
                            _make_broken_ref(
                                f"{b_path}.material",
                                "material",
                                None,
                                "textureTransformBind is missing required 'material' index.",
                                expected_range=_format_range(material_count),
                            )
                        )
                    else:
                        _check_index(
                            ttb["material"],
                            material_count,
                            path=f"{b_path}.material",
                            ref_type="material",
                            broken_refs=mat_broken,
                        )

    for expr_base, expr_root in _iter_vrm1_expression_containers(gltf):
        if not isinstance(expr_root, Mapping):
            err = _make_broken_ref(
                expr_base,
                "structure",
                expr_root,
                f"{expr_base} must be an object, got {type(expr_root).__name__}.",
            )
            morph_broken.append(err)
            mat_broken.append(copy.deepcopy(err))
            continue

        for group_key in ("preset", "custom"):
            if group_key not in expr_root or expr_root[group_key] is None:
                continue
            group = expr_root[group_key]
            g_path = f"{expr_base}.{group_key}"
            if not isinstance(group, Mapping):
                err = _make_broken_ref(
                    g_path,
                    "structure",
                    group,
                    f"{g_path} must be an object.",
                )
                morph_broken.append(err)
                mat_broken.append(copy.deepcopy(err))
                continue
            for expr_name, expr_obj in group.items():
                _check_vrm1_expr_entry(expr_obj, f"{g_path}.{expr_name}")

    exts = gltf.get("extensions") if isinstance(gltf.get("extensions"), Mapping) else {}
    vrm0 = exts.get("VRM")
    if isinstance(vrm0, Mapping) and "blendShapeMaster" in vrm0:
        bsm = vrm0["blendShapeMaster"]
        if not isinstance(bsm, Mapping):
            morph_broken.append(
                _make_broken_ref(
                    "extensions.VRM.blendShapeMaster",
                    "structure",
                    bsm,
                    "VRM.blendShapeMaster must be an object.",
                )
            )
        else:
            groups = bsm.get("blendShapeGroups")
            if groups is not None:
                if not isinstance(groups, list):
                    morph_broken.append(
                        _make_broken_ref(
                            "extensions.VRM.blendShapeMaster.blendShapeGroups",
                            "structure",
                            groups,
                            "VRM.blendShapeMaster.blendShapeGroups must be a list.",
                        )
                    )
                else:
                    for g_idx, grp in enumerate(groups):
                        g_path = f"extensions.VRM.blendShapeMaster.blendShapeGroups[{g_idx}]"
                        if not isinstance(grp, Mapping):
                            morph_broken.append(
                                _make_broken_ref(
                                    g_path,
                                    "structure",
                                    grp,
                                    "VRM 0.x blendShapeGroup must be an object.",
                                )
                            )
                            continue
                        binds = grp.get("binds")
                        if binds is not None:
                            if not isinstance(binds, list):
                                morph_broken.append(
                                    _make_broken_ref(
                                        f"{g_path}.binds",
                                        "structure",
                                        binds,
                                        "VRM 0.x blendShapeGroup.binds must be a list.",
                                    )
                                )
                            else:
                                for b_idx, bind in enumerate(binds):
                                    b_path = f"{g_path}.binds[{b_idx}]"
                                    vrm0_morph_binds_checked += 1
                                    if not isinstance(bind, Mapping):
                                        morph_broken.append(
                                            _make_broken_ref(
                                                b_path,
                                                "structure",
                                                bind,
                                                "VRM 0.x blendShape bind must be an object.",
                                            )
                                        )
                                        continue
                                    m_idx: int | None = None
                                    if "mesh" not in bind:
                                        morph_broken.append(
                                            _make_broken_ref(
                                                f"{b_path}.mesh",
                                                "mesh",
                                                None,
                                                "VRM 0.x blendShape bind is missing 'mesh' index.",
                                                expected_range=_format_range(mesh_count),
                                            )
                                        )
                                    else:
                                        m_idx = _check_index(
                                            bind["mesh"],
                                            mesh_count,
                                            path=f"{b_path}.mesh",
                                            ref_type="mesh",
                                            broken_refs=morph_broken,
                                        )
                                    if "index" not in bind:
                                        morph_broken.append(
                                            _make_broken_ref(
                                                f"{b_path}.index",
                                                "morph_target",
                                                None,
                                                "VRM 0.x blendShape bind is missing morph target 'index'.",
                                                expected_range=(
                                                    _format_range(morph_target_counts[m_idx])
                                                    if m_idx is not None
                                                    else None
                                                ),
                                            )
                                        )
                                    elif m_idx is not None:
                                        _check_index(
                                            bind["index"],
                                            morph_target_counts[m_idx],
                                            path=f"{b_path}.index",
                                            ref_type="morph_target",
                                            broken_refs=morph_broken,
                                        )
                                    elif not _is_int(bind["index"]) or int(bind["index"]) < 0:
                                        morph_broken.append(
                                            _make_broken_ref(
                                                f"{b_path}.index",
                                                "morph_target",
                                                bind["index"],
                                                "VRM 0.x blendShape bind 'index' must be a non-negative integer.",
                                            )
                                        )

                        mat_vals = grp.get("materialValues")
                        if mat_vals is not None:
                            if not isinstance(mat_vals, list):
                                mat_broken.append(
                                    _make_broken_ref(
                                        f"{g_path}.materialValues",
                                        "structure",
                                        mat_vals,
                                        "VRM 0.x blendShapeGroup.materialValues must be a list.",
                                    )
                                )
                            else:
                                for mv_idx, mv in enumerate(mat_vals):
                                    mv_path = f"{g_path}.materialValues[{mv_idx}]"
                                    vrm0_material_values_checked += 1
                                    if not isinstance(mv, Mapping):
                                        mat_broken.append(
                                            _make_broken_ref(
                                                mv_path,
                                                "structure",
                                                mv,
                                                "VRM 0.x materialValue must be an object.",
                                            )
                                        )
                                        continue
                                    m_name = mv.get("materialName")
                                    if not isinstance(m_name, str) or not m_name:
                                        mat_broken.append(
                                            _make_broken_ref(
                                                f"{mv_path}.materialName",
                                                "material",
                                                m_name,
                                                "VRM 0.x materialValue is missing valid 'materialName' string.",
                                            )
                                        )
                                    elif m_name not in material_names:
                                        mat_broken.append(
                                            _make_broken_ref(
                                                f"{mv_path}.materialName",
                                                "material",
                                                m_name,
                                                f"Referenced materialName '{m_name}' was not found in materials[].",
                                            )
                                        )

    total_morph_binds = vrm1_morph_binds_checked + vrm0_morph_binds_checked
    total_mat_binds = (
        mat_color_binds_checked
        + tex_transform_binds_checked
        + vrm0_material_values_checked
    )

    return [
        _make_check(
            "expressions.morph_target_binds",
            "expressions",
            "Expression morph target bind references (node / mesh / morph index)",
            morph_broken,
            {
                "node_count": node_count,
                "mesh_count": mesh_count,
                "vrm1_binds_checked": vrm1_morph_binds_checked,
                "vrm0_binds_checked": vrm0_morph_binds_checked,
                "total_refs_checked": total_morph_binds,
            },
            ok_message=(
                f"All {total_morph_binds} expression morph target bind(s) resolve to "
                f"existing nodes, meshes, and morph target indices."
            ),
            issue_message=(
                f"Detected {len(morph_broken)} broken expression morph target bind "
                f"reference(s) across {total_morph_binds} bind(s)."
            ),
        ),
        _make_check(
            "expressions.material_and_texture_binds",
            "expressions",
            "Expression materialColorBinds and textureTransformBinds references",
            mat_broken,
            {
                "material_count": material_count,
                "material_color_binds_checked": mat_color_binds_checked,
                "texture_transform_binds_checked": tex_transform_binds_checked,
                "vrm0_material_values_checked": vrm0_material_values_checked,
                "total_refs_checked": total_mat_binds,
            },
            ok_message=(
                f"All {total_mat_binds} expression material/texture bind reference(s) "
                f"are within materials [0, {material_count})."
            ),
            issue_message=(
                f"Detected {len(mat_broken)} broken expression material/texture bind "
                f"reference(s) across {total_mat_binds} bind(s)."
            ),
        ),
    ]


# ---------------------------------------------------------------------------
# 7. Skins joints, skeleton, inverseBindMatrices, and node skin refs
# ---------------------------------------------------------------------------


def _check_skins(
    gltf: Mapping[str, Any], counts: Mapping[str, int]
) -> dict[str, Any]:
    skin_count = counts["skins"]
    node_count = counts["nodes"]
    accessor_count = counts["accessors"]
    skins = gltf.get("skins", [])
    nodes = gltf.get("nodes", [])
    accessors = gltf.get("accessors", [])

    broken_refs: list[dict[str, Any]] = []
    joints_checked = 0
    skeletons_checked = 0
    ibm_accessors_checked = 0
    node_skin_refs_checked = 0

    for sk_idx, skin in enumerate(skins):
        sk_path = f"skins[{sk_idx}]"
        joints = skin.get("joints")
        joint_len: int | None = None
        if joints is None:
            broken_refs.append(
                _make_broken_ref(
                    f"{sk_path}.joints",
                    "structure",
                    None,
                    "Skin is missing required 'joints' list.",
                )
            )
        elif not isinstance(joints, list):
            broken_refs.append(
                _make_broken_ref(
                    f"{sk_path}.joints",
                    "structure",
                    joints,
                    f"Skin 'joints' must be a list, got {type(joints).__name__}.",
                )
            )
        else:
            joint_len = len(joints)
            for j_pos, j_node in enumerate(joints):
                joints_checked += 1
                _check_index(
                    j_node,
                    node_count,
                    path=f"{sk_path}.joints[{j_pos}]",
                    ref_type="node",
                    broken_refs=broken_refs,
                )

        if "skeleton" in skin and skin["skeleton"] is not None:
            skeletons_checked += 1
            _check_index(
                skin["skeleton"],
                node_count,
                path=f"{sk_path}.skeleton",
                ref_type="node",
                broken_refs=broken_refs,
            )

        if "inverseBindMatrices" in skin and skin["inverseBindMatrices"] is not None:
            ibm_accessors_checked += 1
            ibm_idx = _check_index(
                skin["inverseBindMatrices"],
                accessor_count,
                path=f"{sk_path}.inverseBindMatrices",
                ref_type="accessor",
                broken_refs=broken_refs,
            )
            if ibm_idx is not None and joint_len is not None:
                acc = accessors[ibm_idx]
                acc_count = acc.get("count")
                if _is_int(acc_count) and int(acc_count) < joint_len:
                    broken_refs.append(
                        _make_broken_ref(
                            f"{sk_path}.inverseBindMatrices",
                            "accessor",
                            ibm_idx,
                            (
                                f"inverseBindMatrices accessor[{ibm_idx}].count ({acc_count}) "
                                f"is smaller than len(skins[{sk_idx}].joints) ({joint_len})."
                            ),
                            expected_range=f">= {joint_len}",
                        )
                    )

    for n_idx, node in enumerate(nodes):
        if "skin" in node and node["skin"] is not None:
            node_skin_refs_checked += 1
            _check_index(
                node["skin"],
                skin_count,
                path=f"nodes[{n_idx}].skin",
                ref_type="skin",
                broken_refs=broken_refs,
            )

    total_refs = (
        joints_checked
        + skeletons_checked
        + ibm_accessors_checked
        + node_skin_refs_checked
    )
    return _make_check(
        "skins.joints_and_refs",
        "skins",
        "Skin joints, skeleton, inverseBindMatrices, and node skin references",
        broken_refs,
        {
            "skin_count": skin_count,
            "node_count": node_count,
            "accessor_count": accessor_count,
            "joints_checked": joints_checked,
            "skeletons_checked": skeletons_checked,
            "ibm_accessors_checked": ibm_accessors_checked,
            "node_skin_refs_checked": node_skin_refs_checked,
            "total_refs_checked": total_refs,
        },
        ok_message=(
            f"All {total_refs} skin joint/skeleton/IBM/node-skin reference(s) "
            f"across {skin_count} skin(s) are valid."
        ),
        issue_message=(
            f"Detected {len(broken_refs)} broken skin reference(s) "
            f"across {skin_count} skin(s)."
        ),
    )


# ---------------------------------------------------------------------------
# 8. VRM humanoid, firstPerson, and meta index references
# ---------------------------------------------------------------------------


def _check_vrm_humanoid_and_first_person(
    gltf: Mapping[str, Any], counts: Mapping[str, int]
) -> dict[str, Any]:
    node_count = counts["nodes"]
    mesh_count = counts["meshes"]
    image_count = counts["images"]
    texture_count = counts["textures"]
    nodes = gltf.get("nodes", [])
    exts = gltf.get("extensions") if isinstance(gltf.get("extensions"), Mapping) else {}

    broken_refs: list[dict[str, Any]] = []
    humanoid_refs_checked = 0
    first_person_refs_checked = 0
    meta_refs_checked = 0

    if "VRMC_vrm" in exts:
        vrm1 = exts["VRMC_vrm"]
        if not isinstance(vrm1, Mapping):
            broken_refs.append(
                _make_broken_ref(
                    "extensions.VRMC_vrm",
                    "structure",
                    vrm1,
                    f"extensions.VRMC_vrm must be an object, got {type(vrm1).__name__}.",
                )
            )
        else:
            humanoid = vrm1.get("humanoid")
            if humanoid is not None:
                if not isinstance(humanoid, Mapping):
                    broken_refs.append(
                        _make_broken_ref(
                            "extensions.VRMC_vrm.humanoid",
                            "structure",
                            humanoid,
                            "VRMC_vrm.humanoid must be an object.",
                        )
                    )
                else:
                    hb = humanoid.get("humanBones")
                    if hb is not None:
                        if not isinstance(hb, Mapping):
                            broken_refs.append(
                                _make_broken_ref(
                                    "extensions.VRMC_vrm.humanoid.humanBones",
                                    "structure",
                                    hb,
                                    "VRMC_vrm.humanoid.humanBones must be an object.",
                                )
                            )
                        else:
                            for bone_name, spec in hb.items():
                                b_path = f"extensions.VRMC_vrm.humanoid.humanBones.{bone_name}"
                                humanoid_refs_checked += 1
                                if not isinstance(spec, Mapping):
                                    broken_refs.append(
                                        _make_broken_ref(
                                            b_path,
                                            "structure",
                                            spec,
                                            f"Humanoid bone '{bone_name}' entry must be an object.",
                                        )
                                    )
                                    continue
                                if "node" not in spec:
                                    broken_refs.append(
                                        _make_broken_ref(
                                            f"{b_path}.node",
                                            "node",
                                            None,
                                            f"Humanoid bone '{bone_name}' is missing required 'node' index.",
                                            expected_range=_format_range(node_count),
                                        )
                                    )
                                else:
                                    _check_index(
                                        spec["node"],
                                        node_count,
                                        path=f"{b_path}.node",
                                        ref_type="node",
                                        broken_refs=broken_refs,
                                    )

            fp = vrm1.get("firstPerson")
            if fp is not None:
                if not isinstance(fp, Mapping):
                    broken_refs.append(
                        _make_broken_ref(
                            "extensions.VRMC_vrm.firstPerson",
                            "structure",
                            fp,
                            "VRMC_vrm.firstPerson must be an object.",
                        )
                    )
                else:
                    annos = fp.get("meshAnnotations")
                    if annos is not None:
                        if not isinstance(annos, list):
                            broken_refs.append(
                                _make_broken_ref(
                                    "extensions.VRMC_vrm.firstPerson.meshAnnotations",
                                    "structure",
                                    annos,
                                    "VRMC_vrm.firstPerson.meshAnnotations must be a list.",
                                )
                            )
                        else:
                            for a_idx, anno in enumerate(annos):
                                a_path = f"extensions.VRMC_vrm.firstPerson.meshAnnotations[{a_idx}]"
                                first_person_refs_checked += 1
                                if not isinstance(anno, Mapping):
                                    broken_refs.append(
                                        _make_broken_ref(
                                            a_path,
                                            "structure",
                                            anno,
                                            "firstPerson meshAnnotation entry must be an object.",
                                        )
                                    )
                                    continue
                                if "node" not in anno:
                                    broken_refs.append(
                                        _make_broken_ref(
                                            f"{a_path}.node",
                                            "node",
                                            None,
                                            "firstPerson meshAnnotation is missing required 'node' index.",
                                            expected_range=_format_range(node_count),
                                        )
                                    )
                                else:
                                    n_idx = _check_index(
                                        anno["node"],
                                        node_count,
                                        path=f"{a_path}.node",
                                        ref_type="node",
                                        broken_refs=broken_refs,
                                    )
                                    if n_idx is not None:
                                        node_obj = nodes[n_idx]
                                        if "mesh" not in node_obj or node_obj["mesh"] is None:
                                            broken_refs.append(
                                                _make_broken_ref(
                                                    f"{a_path}.node",
                                                    "mesh",
                                                    n_idx,
                                                    f"firstPerson meshAnnotation references nodes[{n_idx}] which has no 'mesh'.",
                                                    expected_range=_format_range(mesh_count),
                                                )
                                            )
                                        else:
                                            _check_index(
                                                node_obj["mesh"],
                                                mesh_count,
                                                path=f"{a_path}.node->nodes[{n_idx}].mesh",
                                                ref_type="mesh",
                                                broken_refs=broken_refs,
                                            )

            meta = vrm1.get("meta")
            if isinstance(meta, Mapping) and "thumbnailImage" in meta and meta["thumbnailImage"] is not None:
                meta_refs_checked += 1
                _check_index(
                    meta["thumbnailImage"],
                    image_count,
                    path="extensions.VRMC_vrm.meta.thumbnailImage",
                    ref_type="image",
                    broken_refs=broken_refs,
                )

    if "VRM" in exts:
        vrm0 = exts["VRM"]
        if not isinstance(vrm0, Mapping):
            broken_refs.append(
                _make_broken_ref(
                    "extensions.VRM",
                    "structure",
                    vrm0,
                    f"extensions.VRM must be an object, got {type(vrm0).__name__}.",
                )
            )
        else:
            humanoid0 = vrm0.get("humanoid")
            if isinstance(humanoid0, Mapping):
                hb0 = humanoid0.get("humanBones")
                if hb0 is not None:
                    if not isinstance(hb0, list):
                        broken_refs.append(
                            _make_broken_ref(
                                "extensions.VRM.humanoid.humanBones",
                                "structure",
                                hb0,
                                "VRM.humanoid.humanBones must be a list.",
                            )
                        )
                    else:
                        for b_idx, entry in enumerate(hb0):
                            b_path = f"extensions.VRM.humanoid.humanBones[{b_idx}]"
                            humanoid_refs_checked += 1
                            if not isinstance(entry, Mapping):
                                broken_refs.append(
                                    _make_broken_ref(
                                        b_path,
                                        "structure",
                                        entry,
                                        "VRM 0.x humanBone entry must be an object.",
                                    )
                                )
                                continue
                            if "node" not in entry:
                                broken_refs.append(
                                    _make_broken_ref(
                                        f"{b_path}.node",
                                        "node",
                                        None,
                                        "VRM 0.x humanBone entry is missing 'node' index.",
                                        expected_range=_format_range(node_count),
                                    )
                                )
                            else:
                                _check_index(
                                    entry["node"],
                                    node_count,
                                    path=f"{b_path}.node",
                                    ref_type="node",
                                    broken_refs=broken_refs,
                                )

            fp0 = vrm0.get("firstPerson")
            if isinstance(fp0, Mapping):
                if "firstPersonBone" in fp0 and fp0["firstPersonBone"] is not None:
                    first_person_refs_checked += 1
                    _check_index(
                        fp0["firstPersonBone"],
                        node_count,
                        path="extensions.VRM.firstPerson.firstPersonBone",
                        ref_type="node",
                        broken_refs=broken_refs,
                        allow_minus_one=True,
                    )
                annos0 = fp0.get("meshAnnotations")
                if annos0 is not None:
                    if not isinstance(annos0, list):
                        broken_refs.append(
                            _make_broken_ref(
                                "extensions.VRM.firstPerson.meshAnnotations",
                                "structure",
                                annos0,
                                "VRM.firstPerson.meshAnnotations must be a list.",
                            )
                        )
                    else:
                        for a_idx, anno in enumerate(annos0):
                            a_path = f"extensions.VRM.firstPerson.meshAnnotations[{a_idx}]"
                            first_person_refs_checked += 1
                            if not isinstance(anno, Mapping):
                                broken_refs.append(
                                    _make_broken_ref(
                                        a_path,
                                        "structure",
                                        anno,
                                        "VRM 0.x meshAnnotation entry must be an object.",
                                    )
                                )
                                continue
                            if "mesh" not in anno:
                                broken_refs.append(
                                    _make_broken_ref(
                                        f"{a_path}.mesh",
                                        "mesh",
                                        None,
                                        "VRM 0.x meshAnnotation is missing 'mesh' index.",
                                        expected_range=_format_range(mesh_count),
                                    )
                                )
                            else:
                                _check_index(
                                    anno["mesh"],
                                    mesh_count,
                                    path=f"{a_path}.mesh",
                                    ref_type="mesh",
                                    broken_refs=broken_refs,
                                )

            meta0 = vrm0.get("meta")
            if isinstance(meta0, Mapping) and "texture" in meta0 and meta0["texture"] is not None:
                meta_refs_checked += 1
                _check_index(
                    meta0["texture"],
                    texture_count,
                    path="extensions.VRM.meta.texture",
                    ref_type="texture",
                    broken_refs=broken_refs,
                    allow_minus_one=True,
                )

    total_refs = humanoid_refs_checked + first_person_refs_checked + meta_refs_checked
    return _make_check(
        "extensions.vrm_humanoid_and_first_person",
        "extensions",
        "VRM humanoid, firstPerson, and meta index references",
        broken_refs,
        {
            "node_count": node_count,
            "mesh_count": mesh_count,
            "image_count": image_count,
            "texture_count": texture_count,
            "humanoid_refs_checked": humanoid_refs_checked,
            "first_person_refs_checked": first_person_refs_checked,
            "meta_refs_checked": meta_refs_checked,
            "total_refs_checked": total_refs,
        },
        ok_message=(
            f"All {total_refs} VRM humanoid/firstPerson/meta reference(s) are valid."
        ),
        issue_message=(
            f"Detected {len(broken_refs)} broken VRM humanoid/firstPerson/meta "
            f"reference(s) out of {total_refs} checked."
        ),
    )


# ---------------------------------------------------------------------------
# 9. MToon & Material Extension Texture References
# ---------------------------------------------------------------------------


def _check_material_extension_textures(
    gltf: Mapping[str, Any], counts: Mapping[str, int]
) -> dict[str, Any]:
    texture_count = counts["textures"]
    materials = gltf.get("materials", [])
    exts = gltf.get("extensions") if isinstance(gltf.get("extensions"), Mapping) else {}

    broken_refs: list[dict[str, Any]] = []
    mtoon_refs_checked = 0
    other_mat_ext_refs_checked = 0
    vrm0_mat_prop_refs_checked = 0

    for m_idx, mat in enumerate(materials):
        m_exts = mat.get("extensions")
        if not isinstance(m_exts, Mapping):
            continue

        if "VRMC_materials_mtoon" in m_exts:
            mtoon = m_exts["VRMC_materials_mtoon"]
            mt_path = f"materials[{m_idx}].extensions.VRMC_materials_mtoon"
            if not isinstance(mtoon, Mapping):
                broken_refs.append(
                    _make_broken_ref(
                        mt_path,
                        "structure",
                        mtoon,
                        "VRMC_materials_mtoon must be an object.",
                    )
                )
            else:
                checked_keys: set[str] = set()
                for tk in _MTOON_TEXTURE_KEYS:
                    if tk in mtoon and mtoon[tk] is not None:
                        checked_keys.add(tk)
                        mtoon_refs_checked += 1
                        tex_info = mtoon[tk]
                        t_path = f"{mt_path}.{tk}"
                        if not isinstance(tex_info, Mapping):
                            broken_refs.append(
                                _make_broken_ref(
                                    t_path,
                                    "structure",
                                    tex_info,
                                    f"MToon {tk} must be a textureInfo object.",
                                )
                            )
                        elif "index" not in tex_info:
                            broken_refs.append(
                                _make_broken_ref(
                                    f"{t_path}.index",
                                    "texture",
                                    None,
                                    f"MToon {tk} is missing required 'index'.",
                                    expected_range=_format_range(texture_count),
                                )
                            )
                        else:
                            _check_index(
                                tex_info["index"],
                                texture_count,
                                path=f"{t_path}.index",
                                ref_type="texture",
                                broken_refs=broken_refs,
                            )

                for k, val in mtoon.items():
                    if k in checked_keys or not k.endswith("Texture") or val is None:
                        continue
                    if isinstance(val, Mapping) and "index" in val:
                        mtoon_refs_checked += 1
                        _check_index(
                            val["index"],
                            texture_count,
                            path=f"{mt_path}.{k}.index",
                            ref_type="texture",
                            broken_refs=broken_refs,
                        )

        for ext_name, ext_val in m_exts.items():
            if ext_name in _DEDICATED_MATERIAL_EXTENSIONS:
                continue
            if not isinstance(ext_val, Mapping):
                continue
            for k, val in ext_val.items():
                if k.endswith("Texture") and isinstance(val, Mapping) and "index" in val:
                    other_mat_ext_refs_checked += 1
                    _check_index(
                        val["index"],
                        texture_count,
                        path=f"materials[{m_idx}].extensions.{ext_name}.{k}.index",
                        ref_type="texture",
                        broken_refs=broken_refs,
                    )

    vrm0 = exts.get("VRM")
    if isinstance(vrm0, Mapping):
        mat_props = vrm0.get("materialProperties")
        if isinstance(mat_props, list):
            for mp_idx, mp in enumerate(mat_props):
                if not isinstance(mp, Mapping):
                    continue
                tp = mp.get("textureProperties")
                if not isinstance(tp, Mapping):
                    continue
                for prop_name, tex_idx in tp.items():
                    if tex_idx is None:
                        continue
                    vrm0_mat_prop_refs_checked += 1
                    _check_index(
                        tex_idx,
                        texture_count,
                        path=f"extensions.VRM.materialProperties[{mp_idx}].textureProperties.{prop_name}",
                        ref_type="texture",
                        broken_refs=broken_refs,
                        allow_minus_one=True,
                    )

    total_refs = (
        mtoon_refs_checked + other_mat_ext_refs_checked + vrm0_mat_prop_refs_checked
    )
    return _make_check(
        "extensions.material_textures",
        "extensions",
        "Material extension texture references (VRMC_materials_mtoon / VRM 0.x)",
        broken_refs,
        {
            "texture_count": texture_count,
            "mtoon_refs_checked": mtoon_refs_checked,
            "other_material_ext_refs_checked": other_mat_ext_refs_checked,
            "vrm0_material_prop_refs_checked": vrm0_mat_prop_refs_checked,
            "total_refs_checked": total_refs,
        },
        ok_message=(
            f"All {total_refs} material extension texture reference(s) are within "
            f"textures [0, {texture_count})."
        ),
        issue_message=(
            f"Detected {len(broken_refs)} broken material extension texture "
            f"reference(s) out of {total_refs} checked."
        ),
    )


# ---------------------------------------------------------------------------
# 10. General extension reference index range checks
# ---------------------------------------------------------------------------


def _scan_generic_extension_indices(
    obj: Any,
    path: str,
    counts: Mapping[str, int],
    broken_refs: list[dict[str, Any]],
    *,
    skip_texture_info_keys: bool = False,
) -> int:
    """Recursively range-check well-typed reference index fields in arbitrary extensions."""
    checked = 0
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            child_path = f"{path}.{k}"
            if k in _GENERIC_SINGULAR_KEY_TO_COLLECTION:
                col_key = _GENERIC_SINGULAR_KEY_TO_COLLECTION[k]
                if isinstance(v, (int, bool)):
                    checked += 1
                    _check_index(
                        v,
                        counts[col_key],
                        path=child_path,
                        ref_type=k,
                        broken_refs=broken_refs,
                    )
                    continue
            if k in _GENERIC_PLURAL_KEY_TO_COLLECTION and isinstance(v, list):
                if v and all(isinstance(elem, (int, bool)) for elem in v):
                    col_key = _GENERIC_PLURAL_KEY_TO_COLLECTION[k]
                    singular = k[:-1] if k.endswith("s") else k
                    for pos, elem in enumerate(v):
                        checked += 1
                        _check_index(
                            elem,
                            counts[col_key],
                            path=f"{child_path}[{pos}]",
                            ref_type=singular,
                            broken_refs=broken_refs,
                        )
                    continue
            if (
                not skip_texture_info_keys
                and k.endswith("Texture")
                and isinstance(v, Mapping)
                and "index" in v
            ):
                checked += 1
                _check_index(
                    v["index"],
                    counts["textures"],
                    path=f"{child_path}.index",
                    ref_type="texture",
                    broken_refs=broken_refs,
                )
                if "extensions" in v:
                    checked += _scan_generic_extension_indices(
                        v["extensions"],
                        f"{child_path}.extensions",
                        counts,
                        broken_refs,
                    )
                continue
            if isinstance(v, (Mapping, list)):
                checked += _scan_generic_extension_indices(
                    v,
                    child_path,
                    counts,
                    broken_refs,
                    skip_texture_info_keys=False,
                )
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            if isinstance(item, (Mapping, list)):
                checked += _scan_generic_extension_indices(
                    item,
                    f"{path}[{idx}]",
                    counts,
                    broken_refs,
                )
    return checked


def _check_general_extension_indices(
    gltf: Mapping[str, Any], counts: Mapping[str, int]
) -> dict[str, Any]:
    broken_refs: list[dict[str, Any]] = []
    known_ext_refs_checked = 0
    generic_ext_refs_checked = 0
    extensions_inspected: list[str] = []

    top_exts = gltf.get("extensions") if isinstance(gltf.get("extensions"), Mapping) else {}

    lights_count = 0
    if isinstance(top_exts.get("KHR_lights_punctual"), Mapping):
        lights_list = top_exts["KHR_lights_punctual"].get("lights")
        if isinstance(lights_list, list):
            lights_count = len(lights_list)

    variants_count = 0
    if isinstance(top_exts.get("KHR_materials_variants"), Mapping):
        variants_list = top_exts["KHR_materials_variants"].get("variants")
        if isinstance(variants_list, list):
            variants_count = len(variants_list)

    for ext_name, ext_val in top_exts.items():
        if ext_name in _DEDICATED_TOP_LEVEL_EXTENSIONS:
            continue
        extensions_inspected.append(f"extensions.{ext_name}")
        generic_ext_refs_checked += _scan_generic_extension_indices(
            ext_val, f"extensions.{ext_name}", counts, broken_refs
        )

    for n_idx, node in enumerate(gltf.get("nodes", [])):
        n_exts = node.get("extensions")
        if not isinstance(n_exts, Mapping):
            continue
        for ext_name, ext_val in n_exts.items():
            path = f"nodes[{n_idx}].extensions.{ext_name}"
            if ext_name == "KHR_lights_punctual":
                extensions_inspected.append(path)
                if isinstance(ext_val, Mapping) and "light" in ext_val:
                    known_ext_refs_checked += 1
                    _check_index(
                        ext_val["light"],
                        lights_count,
                        path=f"{path}.light",
                        ref_type="light",
                        broken_refs=broken_refs,
                    )
                continue
            if ext_name in _DEDICATED_NODE_EXTENSIONS:
                continue
            extensions_inspected.append(path)
            generic_ext_refs_checked += _scan_generic_extension_indices(
                ext_val, path, counts, broken_refs
            )

    for t_idx, tex in enumerate(gltf.get("textures", [])):
        t_exts = tex.get("extensions")
        if not isinstance(t_exts, Mapping):
            continue
        for ext_name, ext_val in t_exts.items():
            path = f"textures[{t_idx}].extensions.{ext_name}"
            if ext_name in _DEDICATED_TEXTURE_EXTENSIONS:
                extensions_inspected.append(path)
                if isinstance(ext_val, Mapping) and "source" in ext_val:
                    known_ext_refs_checked += 1
                    _check_index(
                        ext_val["source"],
                        counts["images"],
                        path=f"{path}.source",
                        ref_type="image",
                        broken_refs=broken_refs,
                    )
                continue
            extensions_inspected.append(path)
            generic_ext_refs_checked += _scan_generic_extension_indices(
                ext_val, path, counts, broken_refs
            )

    for m_idx, mesh in enumerate(gltf.get("meshes", [])):
        m_exts = mesh.get("extensions")
        if isinstance(m_exts, Mapping):
            for ext_name, ext_val in m_exts.items():
                path = f"meshes[{m_idx}].extensions.{ext_name}"
                extensions_inspected.append(path)
                generic_ext_refs_checked += _scan_generic_extension_indices(
                    ext_val, path, counts, broken_refs
                )

        prims = mesh.get("primitives")
        if not isinstance(prims, list):
            continue
        for p_idx, prim in enumerate(prims):
            if not isinstance(prim, Mapping):
                continue
            p_exts = prim.get("extensions")
            if not isinstance(p_exts, Mapping):
                continue
            for ext_name, ext_val in p_exts.items():
                path = f"meshes[{m_idx}].primitives[{p_idx}].extensions.{ext_name}"
                if ext_name == "KHR_draco_mesh_compression":
                    extensions_inspected.append(path)
                    if isinstance(ext_val, Mapping) and "bufferView" in ext_val:
                        known_ext_refs_checked += 1
                        _check_index(
                            ext_val["bufferView"],
                            counts["bufferViews"],
                            path=f"{path}.bufferView",
                            ref_type="bufferView",
                            broken_refs=broken_refs,
                        )
                    continue
                if ext_name == "KHR_materials_variants":
                    extensions_inspected.append(path)
                    if isinstance(ext_val, Mapping) and isinstance(
                        ext_val.get("mappings"), list
                    ):
                        for mp_idx, mapping in enumerate(ext_val["mappings"]):
                            mp_path = f"{path}.mappings[{mp_idx}]"
                            if not isinstance(mapping, Mapping):
                                continue
                            if "material" in mapping:
                                known_ext_refs_checked += 1
                                _check_index(
                                    mapping["material"],
                                    counts["materials"],
                                    path=f"{mp_path}.material",
                                    ref_type="material",
                                    broken_refs=broken_refs,
                                )
                            if isinstance(mapping.get("variants"), list):
                                for v_pos, v_ref in enumerate(mapping["variants"]):
                                    known_ext_refs_checked += 1
                                    _check_index(
                                        v_ref,
                                        variants_count,
                                        path=f"{mp_path}.variants[{v_pos}]",
                                        ref_type="variant",
                                        broken_refs=broken_refs,
                                    )
                    continue
                if ext_name in _DEDICATED_PRIMITIVE_EXTENSIONS:
                    continue
                extensions_inspected.append(path)
                generic_ext_refs_checked += _scan_generic_extension_indices(
                    ext_val, path, counts, broken_refs
                )

    for m_idx, mat in enumerate(gltf.get("materials", [])):
        m_exts = mat.get("extensions")
        if not isinstance(m_exts, Mapping):
            continue
        for ext_name, ext_val in m_exts.items():
            if ext_name in _DEDICATED_MATERIAL_EXTENSIONS:
                continue
            path = f"materials[{m_idx}].extensions.{ext_name}"
            extensions_inspected.append(path)
            generic_ext_refs_checked += _scan_generic_extension_indices(
                ext_val,
                path,
                counts,
                broken_refs,
                skip_texture_info_keys=True,
            )

    for col_key in (
        "scenes",
        "images",
        "samplers",
        "skins",
        "accessors",
        "bufferViews",
        "buffers",
        "animations",
        "cameras",
    ):
        for idx, item in enumerate(gltf.get(col_key, [])):
            item_exts = item.get("extensions")
            if not isinstance(item_exts, Mapping):
                continue
            for ext_name, ext_val in item_exts.items():
                path = f"{col_key}[{idx}].extensions.{ext_name}"
                extensions_inspected.append(path)
                generic_ext_refs_checked += _scan_generic_extension_indices(
                    ext_val, path, counts, broken_refs
                )

    total_refs = known_ext_refs_checked + generic_ext_refs_checked
    return _make_check(
        "extensions.general_index_ranges",
        "extensions",
        "General extension reference index range checks",
        broken_refs,
        {
            "extensions_inspected_count": len(extensions_inspected),
            "known_ext_refs_checked": known_ext_refs_checked,
            "generic_ext_refs_checked": generic_ext_refs_checked,
            "total_refs_checked": total_refs,
        },
        ok_message=(
            f"All {total_refs} general extension index reference(s) across "
            f"{len(extensions_inspected)} extension block(s) are within range."
        ),
        issue_message=(
            f"Detected {len(broken_refs)} out-of-range general extension index "
            f"reference(s) across {len(extensions_inspected)} extension block(s)."
        ),
    )


# ---------------------------------------------------------------------------
# 11. Core glTF cross-references
# ---------------------------------------------------------------------------


def _check_gltf_core_references(
    gltf: Mapping[str, Any], counts: Mapping[str, int]
) -> dict[str, Any]:
    broken_refs: list[dict[str, Any]] = []
    refs_checked = 0

    if "scene" in gltf and gltf["scene"] is not None:
        refs_checked += 1
        _check_index(
            gltf["scene"],
            counts["scenes"],
            path="scene",
            ref_type="scene",
            broken_refs=broken_refs,
        )

    for s_idx, scene in enumerate(gltf.get("scenes", [])):
        s_nodes = scene.get("nodes")
        if s_nodes is not None:
            if not isinstance(s_nodes, list):
                broken_refs.append(
                    _make_broken_ref(
                        f"scenes[{s_idx}].nodes",
                        "structure",
                        s_nodes,
                        "scene.nodes must be a list.",
                    )
                )
            else:
                for pos, n_ref in enumerate(s_nodes):
                    refs_checked += 1
                    _check_index(
                        n_ref,
                        counts["nodes"],
                        path=f"scenes[{s_idx}].nodes[{pos}]",
                        ref_type="node",
                        broken_refs=broken_refs,
                    )

    for n_idx, node in enumerate(gltf.get("nodes", [])):
        children = node.get("children")
        if children is not None:
            if not isinstance(children, list):
                broken_refs.append(
                    _make_broken_ref(
                        f"nodes[{n_idx}].children",
                        "structure",
                        children,
                        "node.children must be a list.",
                    )
                )
            else:
                for pos, c_ref in enumerate(children):
                    refs_checked += 1
                    c_idx = _check_index(
                        c_ref,
                        counts["nodes"],
                        path=f"nodes[{n_idx}].children[{pos}]",
                        ref_type="node",
                        broken_refs=broken_refs,
                    )
                    if c_idx is not None and c_idx == n_idx:
                        broken_refs.append(
                            _make_broken_ref(
                                f"nodes[{n_idx}].children[{pos}]",
                                "self_reference",
                                c_idx,
                                f"Node {n_idx} lists itself as its own child.",
                                expected_range=_format_range(counts["nodes"]),
                            )
                        )
        if "mesh" in node and node["mesh"] is not None:
            refs_checked += 1
            _check_index(
                node["mesh"],
                counts["meshes"],
                path=f"nodes[{n_idx}].mesh",
                ref_type="mesh",
                broken_refs=broken_refs,
            )
        if "camera" in node and node["camera"] is not None:
            refs_checked += 1
            _check_index(
                node["camera"],
                counts["cameras"],
                path=f"nodes[{n_idx}].camera",
                ref_type="camera",
                broken_refs=broken_refs,
            )

    for m_idx, mesh in enumerate(gltf.get("meshes", [])):
        prims = mesh.get("primitives")
        if prims is None:
            continue
        if not isinstance(prims, list):
            broken_refs.append(
                _make_broken_ref(
                    f"meshes[{m_idx}].primitives",
                    "structure",
                    prims,
                    "mesh.primitives must be a list.",
                )
            )
            continue
        for p_idx, prim in enumerate(prims):
            p_path = f"meshes[{m_idx}].primitives[{p_idx}]"
            if not isinstance(prim, Mapping):
                broken_refs.append(
                    _make_broken_ref(
                        p_path,
                        "structure",
                        prim,
                        "mesh primitive must be an object.",
                    )
                )
                continue
            if "material" in prim and prim["material"] is not None:
                refs_checked += 1
                _check_index(
                    prim["material"],
                    counts["materials"],
                    path=f"{p_path}.material",
                    ref_type="material",
                    broken_refs=broken_refs,
                )
            if "indices" in prim and prim["indices"] is not None:
                refs_checked += 1
                _check_index(
                    prim["indices"],
                    counts["accessors"],
                    path=f"{p_path}.indices",
                    ref_type="accessor",
                    broken_refs=broken_refs,
                )
            attrs = prim.get("attributes")
            if isinstance(attrs, Mapping):
                for a_name, a_ref in attrs.items():
                    refs_checked += 1
                    _check_index(
                        a_ref,
                        counts["accessors"],
                        path=f"{p_path}.attributes.{a_name}",
                        ref_type="accessor",
                        broken_refs=broken_refs,
                    )
            targets = prim.get("targets")
            if isinstance(targets, list):
                for t_idx, target in enumerate(targets):
                    if isinstance(target, Mapping):
                        for a_name, a_ref in target.items():
                            refs_checked += 1
                            _check_index(
                                a_ref,
                                counts["accessors"],
                                path=f"{p_path}.targets[{t_idx}].{a_name}",
                                ref_type="accessor",
                                broken_refs=broken_refs,
                            )

    for m_idx, mat in enumerate(gltf.get("materials", [])):
        pbr = mat.get("pbrMetallicRoughness")
        if isinstance(pbr, Mapping):
            for tk in ("baseColorTexture", "metallicRoughnessTexture"):
                ti = pbr.get(tk)
                if isinstance(ti, Mapping) and "index" in ti:
                    refs_checked += 1
                    _check_index(
                        ti["index"],
                        counts["textures"],
                        path=f"materials[{m_idx}].pbrMetallicRoughness.{tk}.index",
                        ref_type="texture",
                        broken_refs=broken_refs,
                    )
        for tk in ("normalTexture", "occlusionTexture", "emissiveTexture"):
            ti = mat.get(tk)
            if isinstance(ti, Mapping) and "index" in ti:
                refs_checked += 1
                _check_index(
                    ti["index"],
                    counts["textures"],
                    path=f"materials[{m_idx}].{tk}.index",
                    ref_type="texture",
                    broken_refs=broken_refs,
                )

    for t_idx, tex in enumerate(gltf.get("textures", [])):
        if "source" in tex and tex["source"] is not None:
            refs_checked += 1
            _check_index(
                tex["source"],
                counts["images"],
                path=f"textures[{t_idx}].source",
                ref_type="image",
                broken_refs=broken_refs,
            )
        if "sampler" in tex and tex["sampler"] is not None:
            refs_checked += 1
            _check_index(
                tex["sampler"],
                counts["samplers"],
                path=f"textures[{t_idx}].sampler",
                ref_type="sampler",
                broken_refs=broken_refs,
            )

    for i_idx, img in enumerate(gltf.get("images", [])):
        if "bufferView" in img and img["bufferView"] is not None:
            refs_checked += 1
            _check_index(
                img["bufferView"],
                counts["bufferViews"],
                path=f"images[{i_idx}].bufferView",
                ref_type="bufferView",
                broken_refs=broken_refs,
            )

    for a_idx, acc in enumerate(gltf.get("accessors", [])):
        if "bufferView" in acc and acc["bufferView"] is not None:
            refs_checked += 1
            _check_index(
                acc["bufferView"],
                counts["bufferViews"],
                path=f"accessors[{a_idx}].bufferView",
                ref_type="bufferView",
                broken_refs=broken_refs,
            )
        sparse = acc.get("sparse")
        if isinstance(sparse, Mapping):
            for sk in ("indices", "values"):
                sub = sparse.get(sk)
                if isinstance(sub, Mapping) and "bufferView" in sub:
                    refs_checked += 1
                    _check_index(
                        sub["bufferView"],
                        counts["bufferViews"],
                        path=f"accessors[{a_idx}].sparse.{sk}.bufferView",
                        ref_type="bufferView",
                        broken_refs=broken_refs,
                    )

    for bv_idx, bv in enumerate(gltf.get("bufferViews", [])):
        if "buffer" in bv and bv["buffer"] is not None:
            refs_checked += 1
            _check_index(
                bv["buffer"],
                counts["buffers"],
                path=f"bufferViews[{bv_idx}].buffer",
                ref_type="buffer",
                broken_refs=broken_refs,
            )

    for an_idx, anim in enumerate(gltf.get("animations", [])):
        a_samplers = anim.get("samplers")
        a_sampler_count = len(a_samplers) if isinstance(a_samplers, list) else 0
        if isinstance(a_samplers, list):
            for sp_idx, sp in enumerate(a_samplers):
                if not isinstance(sp, Mapping):
                    continue
                for ak in ("input", "output"):
                    if ak in sp and sp[ak] is not None:
                        refs_checked += 1
                        _check_index(
                            sp[ak],
                            counts["accessors"],
                            path=f"animations[{an_idx}].samplers[{sp_idx}].{ak}",
                            ref_type="accessor",
                            broken_refs=broken_refs,
                        )
        channels = anim.get("channels")
        if isinstance(channels, list):
            for ch_idx, ch in enumerate(channels):
                if not isinstance(ch, Mapping):
                    continue
                if "sampler" in ch and ch["sampler"] is not None:
                    refs_checked += 1
                    _check_index(
                        ch["sampler"],
                        a_sampler_count,
                        path=f"animations[{an_idx}].channels[{ch_idx}].sampler",
                        ref_type="animation_sampler",
                        broken_refs=broken_refs,
                    )
                target = ch.get("target")
                if isinstance(target, Mapping) and "node" in target and target["node"] is not None:
                    refs_checked += 1
                    _check_index(
                        target["node"],
                        counts["nodes"],
                        path=f"animations[{an_idx}].channels[{ch_idx}].target.node",
                        ref_type="node",
                        broken_refs=broken_refs,
                    )

    return _make_check(
        "gltf.core_references",
        "gltf",
        "Core glTF cross-references (scenes, nodes, meshes, materials, buffers)",
        broken_refs,
        {
            "node_count": counts["nodes"],
            "mesh_count": counts["meshes"],
            "material_count": counts["materials"],
            "texture_count": counts["textures"],
            "image_count": counts["images"],
            "accessor_count": counts["accessors"],
            "buffer_view_count": counts["bufferViews"],
            "buffer_count": counts["buffers"],
            "total_refs_checked": refs_checked,
        },
        ok_message=(
            f"All {refs_checked} core glTF cross-reference(s) are within range."
        ),
        issue_message=(
            f"Detected {len(broken_refs)} broken core glTF cross-reference(s) "
            f"out of {refs_checked} checked."
        ),
    )


# ---------------------------------------------------------------------------
# Public API: verify_gltf, formatters, verify_file, CLI
# ---------------------------------------------------------------------------


def verify_gltf(gltf: Mapping[str, Any]) -> dict[str, Any]:
    """Verify reference integrity of a glTF/VRM JSON dict without mutating it."""
    validate_gltf_structure(gltf)
    counts = _collection_counts(gltf)
    vrm_version = _detect_vrm_version(gltf)

    checks: list[dict[str, Any]] = []
    checks.extend(_check_spring_bone(gltf, counts))
    checks.append(_check_node_constraints(gltf, counts))
    checks.extend(_check_expressions(gltf, counts))
    checks.append(_check_skins(gltf, counts))
    checks.append(_check_vrm_humanoid_and_first_person(gltf, counts))
    checks.append(_check_material_extension_textures(gltf, counts))
    checks.append(_check_general_extension_indices(gltf, counts))
    checks.append(_check_gltf_core_references(gltf, counts))

    by_category: dict[str, dict[str, int]] = {
        cat: {
            "total": 0,
            "ok": 0,
            "issue": 0,
            "refs_checked": 0,
            "broken_refs": 0,
        }
        for cat in CATEGORY_ORDER
    }

    ok_checks = 0
    issue_checks = 0
    total_refs_checked = 0
    total_broken_refs = 0

    for chk in checks:
        cat_stats = by_category[chk["category"]]
        cat_stats["total"] += 1
        refs_n = int(chk["evidence"].get("total_refs_checked", 0))
        broken_n = int(chk["evidence"].get("broken_count", 0))
        cat_stats["refs_checked"] += refs_n
        cat_stats["broken_refs"] += broken_n
        total_refs_checked += refs_n
        total_broken_refs += broken_n
        if chk["status"] == "ok":
            ok_checks += 1
            cat_stats["ok"] += 1
        else:
            issue_checks += 1
            cat_stats["issue"] += 1

    overall_status = "issue" if issue_checks > 0 else "ok"

    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "vrm_version": vrm_version,
        "summary": {
            "overall_status": overall_status,
            "ok": issue_checks == 0,
            "total_checks": len(checks),
            "ok_checks": ok_checks,
            "issue_checks": issue_checks,
            "total_refs_checked": total_refs_checked,
            "total_broken_refs": total_broken_refs,
            "by_category": by_category,
        },
        "checks": checks,
    }


def format_report_json(report: Mapping[str, Any], *, indent: int = 2) -> str:
    """Serialize a verification report dict to pretty-printed UTF-8 JSON."""
    if not _is_int(indent) or indent < 0:
        raise VerifyInputError(f"indent must be a non-negative integer, got {indent!r}.")
    return json.dumps(report, ensure_ascii=False, indent=indent) + "\n"


def format_report_text(report: Mapping[str, Any]) -> str:
    """Format a verification report dict as human-readable text."""
    summary = report["summary"]
    lines: list[str] = [
        "=== VRM Output Reference Integrity Verification Report ===",
        f"VRM Version:    {report['vrm_version']}",
        f"Overall Status: {summary['overall_status'].upper()}",
        (
            f"Summary:        {summary['total_checks']} checks | "
            f"{summary['ok_checks']} ok, {summary['issue_checks']} issue | "
            f"{summary['total_refs_checked']} refs checked, "
            f"{summary['total_broken_refs']} broken"
        ),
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
            tag = "OK" if chk["status"] == "ok" else "ISSUE"
            ev = chk["evidence"]
            refs_n = ev.get("total_refs_checked", 0)
            broken_n = ev.get("broken_count", 0)
            lines.append(
                f"  [{tag:5s}] {chk['id']}: {chk['message']} "
                f"(checked={refs_n}, broken={broken_n})"
            )
            for br in ev.get("broken_refs", []):
                rng = f" expected={br['expected_range']}" if br.get("expected_range") else ""
                lines.append(
                    f"          - {br['path']} ({br['ref_type']}, value={br['value']!r}{rng}): "
                    f"{br['reason']}"
                )
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _same_resolved_path(path_a: Path, path_b: Path) -> bool:
    try:
        return path_a.resolve() == path_b.resolve()
    except OSError:
        return str(path_a) == str(path_b)


def verify_file(
    input_path: str | Path,
    *,
    json_output_path: str | Path | None = None,
    text_output_path: str | Path | None = None,
    indent: int = 2,
) -> tuple[dict[str, Any], str]:
    """Read a glTF JSON file, run reference verification, and optionally save reports."""
    if not _is_int(indent) or indent < 0:
        raise VerifyInputError(f"indent must be a non-negative integer, got {indent!r}.")

    in_path = Path(input_path)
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
        raise VerifyInputError(
            "json_output_path and text_output_path must not point to the same file."
        )

    for out_p in out_targets:
        if _same_resolved_path(out_p, in_path):
            raise VerifyInputError(
                f"Refusing to overwrite input file '{in_path}' with output '{out_p}'."
            )

    unknown_chunks: tuple[dict[str, Any], ...] = ()
    if glb_io.is_glb_path(in_path):
        try:
            glb_doc = glb_io.read_glb_file(in_path)
        except glb_io.GlbError as exc:
            raise VerifyInputError(str(exc)) from exc
        gltf_data: Any = glb_doc.gltf
        unknown_chunks = glb_doc.unknown_chunks
    else:
        try:
            raw_text = in_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise VerifyInputError(f"Failed to read input file '{in_path}': {exc}") from exc

        try:
            gltf_data = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise VerifyInputError(
                f"Failed to parse input JSON '{in_path}': {exc}"
            ) from exc

    report = verify_gltf(gltf_data)
    if unknown_chunks:
        report = dict(report)
        report["glb_unknown_chunks"] = [dict(chunk) for chunk in unknown_chunks]

    text_report = format_report_text(report)
    if unknown_chunks:
        text_report = (
            text_report
            + "\n"
            + glb_io.format_unknown_chunks_note(unknown_chunks)
        )
    json_report = format_report_json(report, indent=indent)

    if json_output_path is not None:
        jp = Path(json_output_path)
        jp.parent.mkdir(parents=True, exist_ok=True)
        jp.write_text(json_report, encoding="utf-8")

    if text_output_path is not None:
        tp = Path(text_output_path)
        tp.parent.mkdir(parents=True, exist_ok=True)
        tp.write_text(text_report, encoding="utf-8")

    return report, text_report


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vrm_output_verify",
        description=(
            "Read-only post-conversion reference integrity verifier for "
            "glTF 2.0 / VRM JSON (.gltf/.json) and GLB/VRM (.vrm/.glb) files."
        ),
    )
    parser.add_argument(
        "input",
        help="Path to input glTF JSON (.gltf/.json) or GLB/VRM (.vrm/.glb) file.",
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
        help="Optional output file path for the JSON verification report.",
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
        "--no-fail-on-issue",
        action="store_true",
        help=(
            "Return exit code 0 even when reference integrity issues are "
            "detected (default exits with code 2 when issues exist)."
        ),
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point.

    Exit codes:
    - 0: All verification checks passed (or ``--no-fail-on-issue`` was set).
    - 1: Malformed input, invalid JSON, I/O error, or unsafe output path.
    - 2: One or more reference integrity issues detected.
    """
    parser = _build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        report, text_report = verify_file(
            input_path=args.input,
            json_output_path=args.json_out,
            text_output_path=args.text_out,
            indent=args.indent,
        )
    except (VerifyError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return EXIT_INPUT_ERROR

    if args.format == "text":
        sys.stdout.write(text_report)
    elif args.format == "json":
        sys.stdout.write(format_report_json(report, indent=args.indent))
    else:
        sys.stdout.write(text_report)
        sys.stdout.write("\n")
        sys.stdout.write(format_report_json(report, indent=args.indent))

    if not args.no_fail_on_issue and report["summary"]["issue_checks"] > 0:
        return EXIT_VERIFICATION_FAILED
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
