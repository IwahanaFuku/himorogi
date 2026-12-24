"""Bidirectional VRM 0.x (VRM) <-> VRM 1.0 (VRMC_vrm, VRMC_springBone) converter.

Adjacent module to ``convert_rules.py``, ``convert_apply.py``,
``convert_batch.py``, ``convert_twist.py``, ``convert_expressions.py``,
``convert_expressions_v0.py``, ``convert_expression_fill.py``,
``convert_mtoon.py``, ``vrm_lint.py``, ``convert_annotate.py``, and
``convert_springbone.py`` (without modifying any existing module or its
public API).

Converts glTF 2.0 JSON dictionaries between VRM 0.x (``extensions.VRM``) and
VRM 1.0 (``extensions.VRMC_vrm``, ``extensions.VRMC_springBone``), covering:
- ``meta`` (``VRM.meta`` <-> ``VRMC_vrm.meta``)
- ``humanoid`` (``VRM.humanoid`` <-> ``VRMC_vrm.humanoid``)
- ``firstPerson`` & ``lookAt`` (``VRM.firstPerson`` <->
  ``VRMC_vrm.firstPerson`` + ``VRMC_vrm.lookAt``)
- ``expressions`` (``VRM.blendShapeMaster`` <-> ``VRMC_vrm.expressions``)
- ``SpringBone`` (``VRM.secondaryAnimation`` <-> ``VRMC_springBone``)
- the facing direction of the model itself (-Z <-> +Z), via
  ``convert_orientation.py``; pass the GLB BIN chunk to
  ``convert_version_with_bin`` so that vertices can be turned
- MToon settings (``VRM.materialProperties`` -> ``VRMC_materials_mtoon``), via
  ``convert_mtoon_v0.py``

Design guarantees:
- Pure Python standard library only, no network access.
- All field mappings, enum correspondences, unit scales, coordinate axis
  transforms, and known unconvertible/lossy rules live in an external JSON
  file (default: ``rules/version_mapping.json``) rather than being hard-coded.
- Never silently drops anything: every unmapped or unconvertible item is
  preserved (either in-place for out-of-scope extensions or under
  ``extras.vrm_convert_preserved``) and recorded in
  ``report["kept_unconvertible"]`` with a reason. Every lossy conversion is
  recorded in ``report["information_loss"]`` with a reason and original value.
- Coordinate-system and unit differences (e.g., 0.x vs 1.0 ``firstPerson``
  mesh-vs-node targeting, offset axis handedness, expression weight scale
  0..100 vs 0..1, UV V-origin, SpringBone vector axes) are declared
  explicitly as rules and echoed in ``report["coordinate_and_unit_rules"]``.
- Non-destructive: never mutates the input glTF dict or mapping dict, and
  never overwrites input or mapping files in file/CLI mode.
- Invalid glTF or mapping inputs fail loudly with ``VersionConversionError``
  subclasses and create no output files in file/CLI mode.
- Out of scope: GLB container parsing (``glb_io.py``), Unity/UniVRM runtime
  loading checks, and shaders other than VRM/MToon.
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

import convert_mtoon_v0
import convert_orientation

REPORT_SCHEMA_VERSION = 1
MAPPING_SCHEMA_VERSIONS = frozenset({1})
DEFAULT_MAPPING_PATH = (
    Path(__file__).resolve().parent / "rules" / "version_mapping.json"
)

VRM0_EXTENSION_NAME = "VRM"
VRM1_EXTENSION_NAME = "VRMC_vrm"
VRM1_SPRINGBONE_EXTENSION_NAME = "VRMC_springBone"

_ROUND_DIGITS = 6
_CURVE_EPS = 1e-5
_FLOAT_EPS = 1e-6


class VersionConversionError(ValueError):
    """Base error for VRM 0.x <-> 1.0 version conversion."""


class VersionMappingError(VersionConversionError):
    """Raised when the external version mapping JSON is missing or invalid."""


class VersionInputError(VersionConversionError):
    """Raised when input glTF data, target version, or CLI paths are invalid."""


# ---------------------------------------------------------------------------
# Low-level helpers
# ---------------------------------------------------------------------------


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
    if rounded == 0.0:
        return 0.0
    return rounded


def _same_path(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return a.absolute() == b.absolute()


def _v0_vec3_to_v1(value: Any, axis_scale: Sequence[float]) -> list[float] | None:
    """Convert VRM 0.x ``{x, y, z}`` dict to VRM 1.0 ``[x, y, z]`` list."""
    if not isinstance(value, Mapping):
        return None
    coords: list[float] = []
    for idx, key in enumerate(("x", "y", "z")):
        raw = value.get(key)
        if not _is_number(raw):
            return None
        coords.append(_round_float(float(raw) * float(axis_scale[idx])))
    return coords


def _v1_vec3_to_v0(value: Any, axis_scale: Sequence[float]) -> dict[str, float] | None:
    """Convert VRM 1.0 ``[x, y, z]`` list to VRM 0.x ``{x, y, z}`` dict."""
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        return None
    if not all(_is_number(v) for v in value):
        return None
    return {
        "x": _round_float(float(value[0]) * float(axis_scale[0])),
        "y": _round_float(float(value[1]) * float(axis_scale[1])),
        "z": _round_float(float(value[2]) * float(axis_scale[2])),
    }


def _curves_close(a: Any, b: Sequence[float]) -> bool:
    if not isinstance(a, (list, tuple)) or len(a) != len(b):
        return False
    for va, vb in zip(a, b):
        if not _is_number(va):
            return False
        if abs(float(va) - float(vb)) > _CURVE_EPS:
            return False
    return True


def _vec3_close(a: Sequence[float], b: Sequence[float]) -> bool:
    return (
        len(a) == 3
        and len(b) == 3
        and all(abs(float(x) - float(y)) <= _FLOAT_EPS for x, y in zip(a, b))
    )


def _build_mesh_to_nodes_map(nodes: Sequence[Mapping[str, Any]]) -> dict[int, list[int]]:
    mapping: dict[int, list[int]] = {}
    for node_idx, node in enumerate(nodes):
        mesh_idx = node.get("mesh")
        if _is_int(mesh_idx) and mesh_idx >= 0:
            mapping.setdefault(int(mesh_idx), []).append(node_idx)
    return mapping


def _build_node_to_mesh_map(nodes: Sequence[Mapping[str, Any]]) -> dict[int, int]:
    mapping: dict[int, int] = {}
    for node_idx, node in enumerate(nodes):
        mesh_idx = node.get("mesh")
        if _is_int(mesh_idx) and mesh_idx >= 0:
            mapping[node_idx] = int(mesh_idx)
    return mapping


def _build_material_name_maps(
    materials: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, int], dict[int, str]]:
    name_to_idx: dict[str, int] = {}
    idx_to_name: dict[int, str] = {}
    for idx, mat in enumerate(materials):
        name = mat.get("name")
        if isinstance(name, str) and name:
            idx_to_name[idx] = name
            if name not in name_to_idx:
                name_to_idx[name] = idx
    return name_to_idx, idx_to_name


def _build_texture_image_maps(
    textures: Sequence[Mapping[str, Any]],
    images: Sequence[Mapping[str, Any]],
    has_images: bool,
) -> tuple[dict[int, int], dict[int, int]]:
    tex_to_img: dict[int, int] = {}
    img_to_tex: dict[int, int] = {}
    for tex_idx, tex in enumerate(textures):
        src = tex.get("source")
        if not _is_int(src) or src < 0:
            continue
        if has_images and src >= len(images):
            continue
        tex_to_img[tex_idx] = int(src)
        if int(src) not in img_to_tex:
            img_to_tex[int(src)] = tex_idx
    return tex_to_img, img_to_tex


def _collect_node_chains(
    nodes: Sequence[Mapping[str, Any]], root_idx: int
) -> list[list[int]]:
    """Expand a VRM 0.x root bone into non-overlapping VRM 1.0 joint chains.

    For a linear hierarchy ``a -> b -> c``, returns ``[[a, b, c]]``.
    For a branching node ``a -> [b -> c, d -> e]``, the first child continues
    the current chain ``[a, b, c]`` while each sibling branch starts its own
    chain ``[d, e]`` so no node is driven by multiple springs.
    """
    chains: list[list[int]] = []
    visited: set[int] = set()

    def _walk(start_idx: int) -> None:
        if start_idx in visited:
            return
        chain: list[int] = []
        curr: int | None = start_idx
        pending_branches: list[int] = []
        while curr is not None and curr not in visited:
            visited.add(curr)
            chain.append(curr)
            if 0 <= curr < len(nodes):
                raw_children = nodes[curr].get("children")
                valid_children = (
                    [
                        int(c)
                        for c in raw_children
                        if _is_int(c) and 0 <= int(c) < len(nodes) and int(c) not in visited
                    ]
                    if isinstance(raw_children, list)
                    else []
                )
            else:
                valid_children = []

            if not valid_children:
                curr = None
            else:
                curr = valid_children[0]
                if len(valid_children) > 1:
                    pending_branches.extend(valid_children[1:])

        if chain:
            chains.append(chain)
        for branch_root in pending_branches:
            _walk(branch_root)

    _walk(root_idx)
    return chains


def _collect_subtree_preorder(
    nodes: Sequence[Mapping[str, Any]], root_idx: int
) -> list[int]:
    """Return all node indices in the subtree rooted at ``root_idx`` (pre-order)."""
    result: list[int] = []
    visited: set[int] = set()

    def _dfs(idx: int) -> None:
        if idx in visited:
            return
        visited.add(idx)
        result.append(idx)
        if 0 <= idx < len(nodes):
            raw_children = nodes[idx].get("children")
            if isinstance(raw_children, list):
                for child in raw_children:
                    if _is_int(child) and 0 <= int(child) < len(nodes):
                        _dfs(int(child))

    _dfs(root_idx)
    return result


# ---------------------------------------------------------------------------
# External mapping table loading & validation
# ---------------------------------------------------------------------------


def _require_mapping(obj: Mapping[str, Any], key: str, path: str) -> Mapping[str, Any]:
    val = obj.get(key)
    if not isinstance(val, Mapping):
        raise VersionMappingError(f"Mapping '{path}.{key}' must be an object.")
    return val


def _require_str_dict(obj: Mapping[str, Any], key: str, path: str) -> dict[str, str]:
    val = _require_mapping(obj, key, path)
    out: dict[str, str] = {}
    for k, v in val.items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise VersionMappingError(
                f"Mapping '{path}.{key}' must map strings to strings."
            )
        out[k] = v
    return out


def _require_vec3_numbers(obj: Mapping[str, Any], key: str, path: str) -> list[float]:
    val = obj.get(key)
    if (
        not isinstance(val, list)
        or len(val) != 3
        or not all(_is_number(x) for x in val)
    ):
        raise VersionMappingError(
            f"Mapping '{path}.{key}' must be a 3-element list of finite numbers."
        )
    return [float(x) for x in val]


def _require_nonzero_number(obj: Mapping[str, Any], key: str, path: str) -> float:
    val = obj.get(key)
    if not _is_number(val) or float(val) == 0.0:
        raise VersionMappingError(
            f"Mapping '{path}.{key}' must be a non-zero finite number."
        )
    return float(val)


def validate_version_mapping(mapping: Any) -> dict[str, Any]:
    """Validate an external VRM version mapping dict and return a deep copy."""
    if not isinstance(mapping, Mapping):
        raise VersionMappingError("Version mapping must be a JSON object.")

    schema_ver = mapping.get("schema_version")
    if not _is_int(schema_ver) or schema_ver not in MAPPING_SCHEMA_VERSIONS:
        raise VersionMappingError(
            f"Unsupported mapping schema_version: {schema_ver!r} "
            f"(supported: {sorted(MAPPING_SCHEMA_VERSIONS)})."
        )

    exts = _require_mapping(mapping, "extensions", "mapping")
    v0_ext = _require_mapping(exts, "vrm0", "mapping.extensions")
    v1_ext = _require_mapping(exts, "vrm1", "mapping.extensions")
    for k in ("root", "default_spec_version"):
        if not isinstance(v0_ext.get(k), str) or not v0_ext[k]:
            raise VersionMappingError(
                f"Mapping 'mapping.extensions.vrm0.{k}' must be a non-empty string."
            )
    for k in ("root", "default_spec_version", "spring_bone", "spring_bone_default_spec_version"):
        if not isinstance(v1_ext.get(k), str) or not v1_ext[k]:
            raise VersionMappingError(
                f"Mapping 'mapping.extensions.vrm1.{k}' must be a non-empty string."
            )
    _require_mapping(v0_ext, "out_of_scope_sections", "mapping.extensions.vrm0")
    _require_mapping(v0_ext, "unconvertible_top_level_fields", "mapping.extensions.vrm0")
    _require_mapping(v1_ext, "out_of_scope_sibling_extensions", "mapping.extensions.vrm1")

    rules = _require_mapping(mapping, "coordinate_and_unit_rules", "mapping")
    fp_axis = _require_mapping(rules, "first_person_offset_axis", "mapping.coordinate_and_unit_rules")
    _require_vec3_numbers(fp_axis, "v0_to_v1_axis_scale", "coordinate_and_unit_rules.first_person_offset_axis")
    _require_vec3_numbers(fp_axis, "v1_to_v0_axis_scale", "coordinate_and_unit_rules.first_person_offset_axis")

    expr_scale = _require_mapping(rules, "expression_weight_scale", "mapping.coordinate_and_unit_rules")
    _require_nonzero_number(expr_scale, "v0_to_v1_scale", "coordinate_and_unit_rules.expression_weight_scale")
    _require_nonzero_number(expr_scale, "v1_to_v0_scale", "coordinate_and_unit_rules.expression_weight_scale")

    sb_axis = _require_mapping(rules, "spring_bone_vector_axis", "mapping.coordinate_and_unit_rules")
    _require_vec3_numbers(sb_axis, "v0_to_v1_axis_scale", "coordinate_and_unit_rules.spring_bone_vector_axis")
    _require_vec3_numbers(sb_axis, "v1_to_v0_axis_scale", "coordinate_and_unit_rules.spring_bone_vector_axis")

    sb_scale = _require_mapping(rules, "spring_bone_parameter_scale", "mapping.coordinate_and_unit_rules")
    for k in (
        "stiffness_v0_to_v1_scale",
        "stiffness_v1_to_v0_scale",
        "drag_force_v0_to_v1_scale",
        "drag_force_v1_to_v0_scale",
        "gravity_power_v0_to_v1_scale",
        "gravity_power_v1_to_v0_scale",
        "hit_radius_v0_to_v1_scale",
        "hit_radius_v1_to_v0_scale",
    ):
        _require_nonzero_number(sb_scale, k, "coordinate_and_unit_rules.spring_bone_parameter_scale")

    meta = _require_mapping(mapping, "meta", "mapping")
    _require_str_dict(meta, "v0_to_v1_scalar_fields", "mapping.meta")
    _require_mapping(meta, "v0_string_to_v1_list_fields", "mapping.meta")
    _require_mapping(meta, "thumbnail_field", "mapping.meta")
    _require_str_dict(meta, "v0_field_aliases", "mapping.meta")
    _require_str_dict(meta, "allowed_user_v0_to_v1", "mapping.meta")
    _require_mapping(meta, "allow_disallow_v0_to_bool", "mapping.meta")
    _require_str_dict(meta, "boolean_permission_fields", "mapping.meta")
    comm = _require_mapping(meta, "commercial_usage", "mapping.meta")
    _require_str_dict(comm, "v0_to_v1", "mapping.meta.commercial_usage")
    _require_str_dict(comm, "v1_to_v0", "mapping.meta.commercial_usage")
    _require_mapping(meta, "license_v0_to_v1", "mapping.meta")
    _require_mapping(meta, "v0_only_fields", "mapping.meta")
    _require_mapping(meta, "v1_only_fields", "mapping.meta")
    if not isinstance(meta.get("default_v1_license_url"), str) or not meta["default_v1_license_url"]:
        raise VersionMappingError("Mapping 'mapping.meta.default_v1_license_url' must be a non-empty string.")

    hum = _require_mapping(mapping, "humanoid", "mapping")
    _require_str_dict(hum, "v0_to_v1_bone_names", "mapping.humanoid")
    if not isinstance(hum.get("v0_mecanim_settings"), list):
        raise VersionMappingError("Mapping 'mapping.humanoid.v0_mecanim_settings' must be a list.")
    if not isinstance(hum.get("v0_bone_extra_fields"), list):
        raise VersionMappingError("Mapping 'mapping.humanoid.v0_bone_extra_fields' must be a list.")

    fp = _require_mapping(mapping, "firstPerson", "mapping")
    _require_str_dict(fp, "flag_v0_to_v1", "mapping.firstPerson")
    _require_str_dict(fp, "look_at_type_v0_to_v1", "mapping.firstPerson")
    _require_str_dict(fp, "look_at_range_maps_v0_to_v1", "mapping.firstPerson")
    _require_str_dict(fp, "range_map_fields_v0_to_v1", "mapping.firstPerson")
    curve = fp.get("v0_default_linear_curve")
    if not isinstance(curve, list) or not all(_is_number(x) for x in curve):
        raise VersionMappingError("Mapping 'mapping.firstPerson.v0_default_linear_curve' must be a list of numbers.")

    expr = _require_mapping(mapping, "expressions", "mapping")
    _require_str_dict(expr, "preset_v0_to_v1", "mapping.expressions")
    _require_str_dict(expr, "v0_preset_display_names", "mapping.expressions")
    non_eq = _require_mapping(expr, "non_equivalent_presets", "mapping.expressions")
    _require_mapping(non_eq, "v0_without_v1", "mapping.expressions.non_equivalent_presets")
    _require_mapping(non_eq, "v1_without_v0", "mapping.expressions.non_equivalent_presets")
    _require_str_dict(expr, "material_color_property_v0_to_v1", "mapping.expressions")
    if not isinstance(expr.get("v0_custom_preset_name"), str) or not expr["v0_custom_preset_name"]:
        raise VersionMappingError("Mapping 'mapping.expressions.v0_custom_preset_name' must be a non-empty string.")
    if not isinstance(expr.get("v1_override_fields"), list):
        raise VersionMappingError("Mapping 'mapping.expressions.v1_override_fields' must be a list.")
    if not isinstance(expr.get("texture_transform_v0_property"), str):
        raise VersionMappingError("Mapping 'mapping.expressions.texture_transform_v0_property' must be a string.")

    sb = _require_mapping(mapping, "springBone", "mapping")
    _require_str_dict(sb, "v0_bone_group_fields", "mapping.springBone")
    _require_str_dict(sb, "v0_field_aliases", "mapping.springBone")
    _require_mapping(sb, "default_joint_params", "mapping.springBone")
    agg = sb.get("v1_to_v0_joint_aggregation")
    if agg not in ("root", "mean"):
        raise VersionMappingError(
            f"Mapping 'mapping.springBone.v1_to_v0_joint_aggregation' must be 'root' or 'mean', got {agg!r}."
        )
    cap_strat = sb.get("v1_to_v0_capsule_strategy")
    if cap_strat not in ("endpoint_spheres", "midpoint_sphere"):
        raise VersionMappingError(
            f"Mapping 'mapping.springBone.v1_to_v0_capsule_strategy' must be 'endpoint_spheres' or 'midpoint_sphere', got {cap_strat!r}."
        )

    return copy.deepcopy(dict(mapping))


def load_version_mapping(path: str | Path | None = None) -> dict[str, Any]:
    """Load and validate an external VRM version mapping JSON file."""
    target = Path(path) if path is not None else DEFAULT_MAPPING_PATH
    try:
        raw_text = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise VersionMappingError(
            f"Failed to read version mapping file '{target}': {exc}"
        ) from exc

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise VersionMappingError(
            f"Invalid JSON in version mapping file '{target}': {exc}"
        ) from exc

    return validate_version_mapping(data)


# ---------------------------------------------------------------------------
# Input validation & version detection
# ---------------------------------------------------------------------------


def _validate_gltf_structure(gltf: Any) -> None:
    if not isinstance(gltf, Mapping):
        raise VersionInputError("Invalid glTF input: top-level value must be a JSON object.")

    asset = gltf.get("asset")
    if not isinstance(asset, Mapping) or not isinstance(asset.get("version"), str) or not asset["version"].strip():
        raise VersionInputError(
            "Invalid glTF input: missing or invalid 'asset.version' string."
        )

    extensions = gltf.get("extensions")
    if not isinstance(extensions, Mapping):
        raise VersionInputError(
            "Invalid glTF input: missing or non-object 'extensions' field."
        )

    for arr_key in ("nodes", "meshes", "materials", "textures", "images"):
        if arr_key in gltf:
            arr = gltf[arr_key]
            if not isinstance(arr, list) or not all(isinstance(item, Mapping) for item in arr):
                raise VersionInputError(
                    f"Invalid glTF input: '{arr_key}' must be a list of JSON objects."
                )

    for str_arr_key in ("extensionsUsed", "extensionsRequired"):
        if str_arr_key in gltf:
            arr = gltf[str_arr_key]
            if not isinstance(arr, list) or not all(isinstance(item, str) for item in arr):
                raise VersionInputError(
                    f"Invalid glTF input: '{str_arr_key}' must be a list of strings."
                )


def detect_vrm_version(
    gltf: Mapping[str, Any], *, mapping: Mapping[str, Any] | None = None
) -> str:
    """Detect whether a glTF dict is VRM ``'0.x'`` or VRM ``'1.0'``."""
    _validate_gltf_structure(gltf)
    if mapping is not None:
        v0_root = mapping["extensions"]["vrm0"]["root"]
        v1_root = mapping["extensions"]["vrm1"]["root"]
    else:
        v0_root = VRM0_EXTENSION_NAME
        v1_root = VRM1_EXTENSION_NAME

    exts = gltf["extensions"]
    has_v0 = v0_root in exts
    has_v1 = v1_root in exts

    if has_v0 and has_v1:
        raise VersionInputError(
            f"Ambiguous glTF input: contains both '{v0_root}' (0.x) and '{v1_root}' (1.0) extensions."
        )
    if has_v0:
        if not isinstance(exts[v0_root], Mapping):
            raise VersionInputError(
                f"Invalid glTF input: 'extensions.{v0_root}' must be a JSON object."
            )
        return "0.x"
    if has_v1:
        if not isinstance(exts[v1_root], Mapping):
            raise VersionInputError(
                f"Invalid glTF input: 'extensions.{v1_root}' must be a JSON object."
            )
        return "1.0"

    raise VersionInputError(
        f"Invalid glTF input: neither '{v0_root}' (VRM 0.x) nor '{v1_root}' (VRM 1.0) extension is present."
    )


def _normalize_target_version(target_version: str | None, source_version: str) -> str:
    if target_version is None or (isinstance(target_version, str) and target_version.strip().lower() == "auto"):
        return "1.0" if source_version == "0.x" else "0.x"

    if not isinstance(target_version, str):
        raise VersionInputError(
            f"Invalid target_version: expected '0.x', '1.0', or 'auto', got {target_version!r}."
        )

    norm = target_version.strip().lower()
    if norm in ("1", "1.0", "vrm1", "vrm1.0"):
        resolved = "1.0"
    elif norm in ("0", "0.0", "0.x", "vrm0", "vrm0.x"):
        resolved = "0.x"
    else:
        raise VersionInputError(
            f"Invalid target_version {target_version!r}: must be '0.x', '1.0', or 'auto'."
        )

    if resolved == source_version:
        raise VersionInputError(
            f"Input glTF is already VRM {source_version}; target_version '{resolved}' requires no conversion."
        )
    return resolved


# ---------------------------------------------------------------------------
# Conversion tracking context
# ---------------------------------------------------------------------------


class _ConversionContext:
    """Collects conversion traces, preserved unconvertible items, and loss records."""

    def __init__(
        self,
        source_version: str,
        target_version: str,
        mapping: dict[str, Any],
        mapping_source: str,
        gltf_source: Mapping[str, Any],
    ) -> None:
        self.source_version = source_version
        self.target_version = target_version
        self.direction = f"{source_version}->{target_version}"
        self.mapping = mapping
        self.mapping_source = mapping_source

        nodes = gltf_source.get("nodes", [])
        materials = gltf_source.get("materials", [])
        textures = gltf_source.get("textures", [])
        images = gltf_source.get("images", [])
        self.nodes: list[Mapping[str, Any]] = list(nodes) if isinstance(nodes, list) else []
        self.meshes: list[Mapping[str, Any]] = list(gltf_source.get("meshes", [])) if isinstance(gltf_source.get("meshes"), list) else []
        self.materials: list[Mapping[str, Any]] = list(materials) if isinstance(materials, list) else []
        self.textures: list[Mapping[str, Any]] = list(textures) if isinstance(textures, list) else []
        self.images: list[Mapping[str, Any]] = list(images) if isinstance(images, list) else []
        self.has_images = "images" in gltf_source

        self.mesh_to_nodes = _build_mesh_to_nodes_map(self.nodes)
        self.node_to_mesh = _build_node_to_mesh_map(self.nodes)
        self.mat_name_to_idx, self.mat_idx_to_name = _build_material_name_maps(self.materials)
        self.tex_to_img, self.img_to_tex = _build_texture_image_maps(
            self.textures, self.images, self.has_images
        )

        self.converted: list[dict[str, Any]] = []
        self.kept_unconvertible: list[dict[str, Any]] = []
        self.information_loss: list[dict[str, Any]] = []
        self.preserved_in_extras: dict[str, dict[str, Any]] = {}
        self.rule_counts: dict[str, int] = {}
        self.sections_converted: list[str] = []
        # Set by convert_version_with_bin before any section is converted.
        self.orientation: dict[str, Any] = {}

    def vector_axis_scale(self, rule_id: str) -> list[float]:
        """Axis signs for vectors stored in the VRM extensions.

        The mapping describes a model that is turned to face the target
        version's direction. If the model could not be turned, the vectors have
        to stay with it, so the half turn is taken out again.
        """
        rules = self.mapping["coordinate_and_unit_rules"]
        key = "v0_to_v1_axis_scale" if self.source_version == "0.x" else "v1_to_v0_axis_scale"
        scale = [float(v) for v in rules[rule_id][key]]
        if self.orientation.get("status") == convert_orientation.STATUS_NOT_ROTATED:
            scale = [scale[0] * -1.0, scale[1], scale[2] * -1.0]
        return scale

    def mark_section(self, section: str) -> None:
        if section not in self.sections_converted:
            self.sections_converted.append(section)

    def mark_rule(self, rule_id: str, count: int = 1) -> None:
        self.rule_counts[rule_id] = self.rule_counts.get(rule_id, 0) + count

    def _store_preserved(
        self, source_path: str, category: str, reason: str, value: Any
    ) -> str:
        key = source_path
        suffix = 1
        while key in self.preserved_in_extras:
            suffix += 1
            key = f"{source_path}#{suffix}"
        self.preserved_in_extras[key] = {
            "category": category,
            "reason": reason,
            "value": copy.deepcopy(value),
        }
        return f"extras.vrm_convert_preserved.items[{key!r}]"

    def add_converted(
        self,
        section: str,
        source_path: str,
        target_path: str,
        rule_id: str,
        note: str = "",
    ) -> None:
        self.converted.append(
            {
                "section": section,
                "source_path": source_path,
                "target_path": target_path,
                "rule_id": rule_id,
                "note": note,
            }
        )

    def add_kept_unconvertible(
        self,
        section: str,
        source_path: str,
        value: Any,
        reason: str,
        detail: str,
        *,
        preserved_at: str | None = None,
    ) -> None:
        if preserved_at is None:
            loc = self._store_preserved(source_path, "kept_unconvertible", reason, value)
        else:
            loc = preserved_at
        self.kept_unconvertible.append(
            {
                "section": section,
                "source_path": source_path,
                "preserved_at": loc,
                "reason": reason,
                "detail": detail,
                "value": copy.deepcopy(value),
            }
        )

    def add_information_loss(
        self,
        section: str,
        source_path: str,
        target_path: str,
        reason: str,
        detail: str,
        original_value: Any,
        converted_value: Any,
        *,
        preserve: bool = True,
    ) -> None:
        loc = (
            self._store_preserved(source_path, "information_loss", reason, original_value)
            if preserve
            else None
        )
        self.information_loss.append(
            {
                "section": section,
                "source_path": source_path,
                "target_path": target_path,
                "reason": reason,
                "detail": detail,
                "original_value": copy.deepcopy(original_value),
                "converted_value": copy.deepcopy(converted_value),
                "preserved_at": loc,
            }
        )

    def build_report(self) -> dict[str, Any]:
        rules_cfg = self.mapping["coordinate_and_unit_rules"]
        coord_rules_report: list[dict[str, Any]] = []
        for rule_id, rule_def in rules_cfg.items():
            if not isinstance(rule_def, Mapping):
                continue
            params = {
                k: copy.deepcopy(v)
                for k, v in rule_def.items()
                if k not in ("domain", "description")
            }
            coord_rules_report.append(
                {
                    "rule_id": rule_id,
                    "domain": str(rule_def.get("domain", "general")),
                    "direction": self.direction,
                    "description": str(rule_def.get("description", "")),
                    "parameters": params,
                    "applied_count": self.rule_counts.get(rule_id, 0),
                }
            )

        return {
            "schema_version": REPORT_SCHEMA_VERSION,
            "source_version": self.source_version,
            "target_version": self.target_version,
            "direction": self.direction,
            "mapping_file": self.mapping_source,
            "mapping_schema_version": self.mapping["schema_version"],
            "coordinate_and_unit_rules": coord_rules_report,
            "orientation": copy.deepcopy(self.orientation),
            "summary": {
                "converted_count": len(self.converted),
                "kept_unconvertible_count": len(self.kept_unconvertible),
                "information_loss_count": len(self.information_loss),
                "sections_converted": list(self.sections_converted),
                "preserved_in_extras": bool(self.preserved_in_extras),
                "orientation": self.orientation.get("status"),
            },
            "converted": self.converted,
            "kept_unconvertible": self.kept_unconvertible,
            "information_loss": self.information_loss,
        }


# ---------------------------------------------------------------------------
# Section converters: 0.x -> 1.0
# ---------------------------------------------------------------------------


def _convert_meta_v0_to_v1(
    v0_meta: Mapping[str, Any], ctx: _ConversionContext
) -> dict[str, Any]:
    ctx.mark_section("meta")
    cfg = ctx.mapping["meta"]
    scalar_map: dict[str, str] = cfg["v0_to_v1_scalar_fields"]
    list_map: Mapping[str, Mapping[str, Any]] = cfg["v0_string_to_v1_list_fields"]
    thumb_cfg: Mapping[str, Any] = cfg["thumbnail_field"]
    aliases: dict[str, str] = cfg["v0_field_aliases"]
    allowed_map: dict[str, str] = cfg["allowed_user_v0_to_v1"]
    allow_bool_map: Mapping[str, bool] = cfg["allow_disallow_v0_to_bool"]
    bool_perm_fields: dict[str, str] = cfg["boolean_permission_fields"]
    comm_cfg: Mapping[str, Any] = cfg["commercial_usage"]
    lic_map: Mapping[str, Mapping[str, Any]] = cfg["license_v0_to_v1"]
    v0_only: Mapping[str, Mapping[str, Any]] = cfg["v0_only_fields"]

    v1_meta: dict[str, Any] = {}
    handled_canonical: set[str] = set()

    for raw_key, value in v0_meta.items():
        key = aliases.get(raw_key, raw_key)
        src_path = f"VRM.meta.{raw_key}"

        if key in handled_canonical:
            ctx.add_kept_unconvertible(
                "meta",
                src_path,
                value,
                "duplicate_alias_field",
                f"Alias '{raw_key}' duplicates canonical field '{key}'.",
            )
            continue

        if key in scalar_map:
            target_key = scalar_map[key]
            v1_meta[target_key] = copy.deepcopy(value)
            handled_canonical.add(key)
            ctx.add_converted(
                "meta", src_path, f"VRMC_vrm.meta.{target_key}", "meta_scalar"
            )
            continue

        if key in list_map:
            target_key = str(list_map[key]["v1_field"])
            if isinstance(value, str):
                v1_meta[target_key] = [value] if value.strip() else []
                handled_canonical.add(key)
                ctx.add_converted(
                    "meta",
                    src_path,
                    f"VRMC_vrm.meta.{target_key}",
                    "meta_string_to_list",
                )
            else:
                ctx.add_kept_unconvertible(
                    "meta",
                    src_path,
                    value,
                    "invalid_field_type",
                    f"Expected string for '{src_path}', got {type(value).__name__}.",
                )
            continue

        if key == thumb_cfg["v0_field"]:
            v1_thumb_key = str(thumb_cfg["v1_field"])
            unset_val = thumb_cfg.get("v0_unset_value", -1)
            if _is_int(value) and value == unset_val:
                handled_canonical.add(key)
                ctx.add_converted(
                    "meta",
                    src_path,
                    f"VRMC_vrm.meta.{v1_thumb_key}",
                    "meta_thumbnail_unset",
                    "VRM 0.x texture=-1 indicates no thumbnail; omitted in VRM 1.0.",
                )
            elif _is_int(value) and int(value) in ctx.tex_to_img:
                img_idx = ctx.tex_to_img[int(value)]
                v1_meta[v1_thumb_key] = img_idx
                handled_canonical.add(key)
                ctx.add_converted(
                    "meta",
                    src_path,
                    f"VRMC_vrm.meta.{v1_thumb_key}",
                    "meta_texture_to_image",
                    f"Resolved glTF texture[{value}].source -> image[{img_idx}].",
                )
            else:
                ctx.add_kept_unconvertible(
                    "meta",
                    src_path,
                    value,
                    "thumbnail_texture_unresolvable",
                    f"VRM 0.x meta.texture={value!r} cannot be resolved to a glTF images[] index via textures[].source.",
                )
            continue

        if key == "allowedUserName":
            if isinstance(value, str) and value in allowed_map:
                v1_meta["avatarPermission"] = allowed_map[value]
                handled_canonical.add(key)
                ctx.add_converted(
                    "meta", src_path, "VRMC_vrm.meta.avatarPermission", "meta_allowed_user"
                )
            else:
                ctx.add_kept_unconvertible(
                    "meta",
                    src_path,
                    value,
                    "unmapped_enum_value",
                    f"allowedUserName={value!r} is not in mapping table.",
                )
            continue

        if key in bool_perm_fields:
            target_key = bool_perm_fields[key]
            if isinstance(value, str) and value in allow_bool_map:
                v1_meta[target_key] = bool(allow_bool_map[value])
                handled_canonical.add(key)
                ctx.add_converted(
                    "meta", src_path, f"VRMC_vrm.meta.{target_key}", "meta_allow_disallow"
                )
            else:
                ctx.add_kept_unconvertible(
                    "meta",
                    src_path,
                    value,
                    "unmapped_enum_value",
                    f"{key}={value!r} is not in Allow/Disallow mapping table.",
                )
            continue

        if key == comm_cfg["v0_field"]:
            v1_comm_key = str(comm_cfg["v1_field"])
            v0_to_v1_comm = comm_cfg["v0_to_v1"]
            if isinstance(value, str) and value in v0_to_v1_comm:
                v1_meta[v1_comm_key] = v0_to_v1_comm[value]
                handled_canonical.add(key)
                ctx.add_converted(
                    "meta",
                    src_path,
                    f"VRMC_vrm.meta.{v1_comm_key}",
                    "meta_commercial_usage",
                    f"Mapped 0.x binary '{value}' -> 1.0 '{v0_to_v1_comm[value]}'.",
                )
            else:
                ctx.add_kept_unconvertible(
                    "meta",
                    src_path,
                    value,
                    "unmapped_enum_value",
                    f"{key}={value!r} is not in commercial_usage mapping table.",
                )
            continue

        if key == "licenseName":
            if isinstance(value, str) and value in lic_map:
                spec = lic_map[value]
                v1_meta["licenseUrl"] = spec["licenseUrl"]
                v1_meta["allowRedistribution"] = bool(spec["allowRedistribution"])
                v1_meta["modification"] = spec["modification"]
                v1_meta["creditNotation"] = spec["creditNotation"]
                handled_canonical.add(key)
                ctx.add_converted(
                    "meta",
                    src_path,
                    "VRMC_vrm.meta.licenseUrl",
                    "meta_license_preset",
                    f"Mapped VRM 0.x licenseName '{value}' to VRM 1.0 license fields.",
                )
                if spec.get("lossy"):
                    ctx.add_information_loss(
                        "meta",
                        src_path,
                        "VRMC_vrm.meta.licenseUrl",
                        str(spec.get("loss_reason", "lossy_license_mapping")),
                        str(spec.get("loss_detail", f"License '{value}' is lossy in VRM 1.0.")),
                        value,
                        {
                            "licenseUrl": v1_meta["licenseUrl"],
                            "allowRedistribution": v1_meta["allowRedistribution"],
                            "modification": v1_meta["modification"],
                            "creditNotation": v1_meta["creditNotation"],
                        },
                    )
            else:
                ctx.add_kept_unconvertible(
                    "meta",
                    src_path,
                    value,
                    "unmapped_license_name",
                    f"VRM 0.x licenseName={value!r} is not in mapping table.",
                )
            continue

        if key in v0_only:
            info = v0_only[key]
            ctx.add_kept_unconvertible(
                "meta",
                src_path,
                value,
                str(info.get("reason", "no_vrm1_equivalent_field")),
                str(info.get("detail", f"VRM 0.x meta field '{key}' has no VRM 1.0 equivalent.")),
            )
            continue

        ctx.add_kept_unconvertible(
            "meta",
            src_path,
            value,
            "unmapped_meta_field",
            f"VRM 0.x meta field '{raw_key}' is not in the mapping table.",
        )

    if "licenseUrl" not in v1_meta:
        v1_meta["licenseUrl"] = cfg["default_v1_license_url"]

    return v1_meta


def _convert_humanoid_v0_to_v1(
    v0_humanoid: Mapping[str, Any], ctx: _ConversionContext
) -> dict[str, Any]:
    ctx.mark_section("humanoid")
    cfg = ctx.mapping["humanoid"]
    bone_map: dict[str, str] = cfg["v0_to_v1_bone_names"]
    mecanim_keys: set[str] = set(cfg["v0_mecanim_settings"])
    bone_extra_keys: set[str] = set(cfg["v0_bone_extra_fields"])

    v1_human_bones: dict[str, dict[str, int]] = {}
    raw_bones = v0_humanoid.get("humanBones")
    if isinstance(raw_bones, list):
        for idx, entry in enumerate(raw_bones):
            src_path = f"VRM.humanoid.humanBones[{idx}]"
            if not isinstance(entry, Mapping):
                ctx.add_kept_unconvertible(
                    "humanoid",
                    src_path,
                    entry,
                    "invalid_human_bone_entry",
                    "Humanoid bone entry must be a JSON object.",
                )
                continue
            bone_name = entry.get("bone")
            node_idx = entry.get("node")
            if not isinstance(bone_name, str) or bone_name not in bone_map:
                ctx.add_kept_unconvertible(
                    "humanoid",
                    src_path,
                    entry,
                    "unmapped_humanoid_bone",
                    f"Humanoid bone name {bone_name!r} is not in the mapping table.",
                )
                continue
            if not _is_int(node_idx) or int(node_idx) < 0:
                ctx.add_kept_unconvertible(
                    "humanoid",
                    src_path,
                    entry,
                    "invalid_human_bone_node",
                    f"Humanoid bone '{bone_name}' has invalid node index {node_idx!r}.",
                )
                continue

            v1_bone = bone_map[bone_name]
            v1_human_bones[v1_bone] = {"node": int(node_idx)}
            note = (
                f"Renamed thumb bone '{bone_name}' -> '{v1_bone}'."
                if bone_name != v1_bone
                else ""
            )
            ctx.add_converted(
                "humanoid",
                src_path,
                f"VRMC_vrm.humanoid.humanBones.{v1_bone}",
                "humanoid_bone_mapping",
                note,
            )

            non_default_extras: dict[str, Any] = {}
            for ek, ev in entry.items():
                if ek in ("bone", "node"):
                    continue
                if ek in bone_extra_keys:
                    if ek == "useDefaultValues" and ev is True:
                        continue
                    non_default_extras[ek] = ev
                else:
                    ctx.add_kept_unconvertible(
                        "humanoid",
                        f"{src_path}.{ek}",
                        ev,
                        "unmapped_humanoid_bone_field",
                        f"Unknown humanoid bone field '{ek}' is not in the mapping table.",
                    )
            if non_default_extras:
                ctx.add_information_loss(
                    "humanoid",
                    src_path,
                    f"VRMC_vrm.humanoid.humanBones.{v1_bone}",
                    "vrm1_removed_mecanim_muscle_settings",
                    f"VRM 1.0 removed per-bone Unity Mecanim muscle settings on '{bone_name}'.",
                    non_default_extras,
                    {"node": int(node_idx)},
                )
    elif raw_bones is not None:
        ctx.add_kept_unconvertible(
            "humanoid",
            "VRM.humanoid.humanBones",
            raw_bones,
            "invalid_field_type",
            "VRM.humanoid.humanBones must be a list.",
        )

    present_mecanim: dict[str, Any] = {}
    for key, val in v0_humanoid.items():
        if key == "humanBones":
            continue
        if key in mecanim_keys:
            present_mecanim[key] = val
        else:
            ctx.add_kept_unconvertible(
                "humanoid",
                f"VRM.humanoid.{key}",
                val,
                "unmapped_humanoid_field",
                f"VRM 0.x humanoid field '{key}' is not in the mapping table.",
            )

    if present_mecanim:
        defaults = cfg.get("v0_default_mecanim_settings", {})
        non_default_mecanim = {
            k: v for k, v in present_mecanim.items() if defaults.get(k) != v
        }
        if non_default_mecanim:
            ctx.add_information_loss(
                "humanoid",
                "VRM.humanoid.mecanimSettings",
                "VRMC_vrm.humanoid",
                "vrm1_removed_mecanim_muscle_settings",
                "VRM 1.0 removed Unity Mecanim stretch/twist/DoF humanoid settings.",
                non_default_mecanim,
                None,
            )
        else:
            ctx.add_converted(
                "humanoid",
                "VRM.humanoid.mecanimSettings",
                "VRMC_vrm.humanoid",
                "humanoid_default_mecanim_omitted",
                "Default VRM 0.x Mecanim settings omitted in VRM 1.0.",
            )

    return {"humanBones": v1_human_bones}


def _convert_first_person_v0_to_v1(
    v0_fp: Mapping[str, Any],
    head_node: int | None,
    ctx: _ConversionContext,
) -> tuple[dict[str, Any], dict[str, Any]]:
    ctx.mark_section("firstPerson")
    fp_cfg = ctx.mapping["firstPerson"]
    flag_map: dict[str, str] = fp_cfg["flag_v0_to_v1"]
    look_type_map: dict[str, str] = fp_cfg["look_at_type_v0_to_v1"]
    range_maps: dict[str, str] = fp_cfg["look_at_range_maps_v0_to_v1"]
    range_fields: dict[str, str] = fp_cfg["range_map_fields_v0_to_v1"]
    default_curve: list[float] = fp_cfg["v0_default_linear_curve"]
    offset_scale = ctx.vector_axis_scale("first_person_offset_axis")

    v1_fp: dict[str, Any] = {}
    v1_look_at: dict[str, Any] = {}

    for key, val in v0_fp.items():
        src_path = f"VRM.firstPerson.{key}"

        if key == "meshAnnotations":
            if not isinstance(val, list):
                ctx.add_kept_unconvertible(
                    "firstPerson",
                    src_path,
                    val,
                    "invalid_field_type",
                    "VRM.firstPerson.meshAnnotations must be a list.",
                )
                continue
            out_annos: list[dict[str, Any]] = []
            for a_idx, anno in enumerate(val):
                a_path = f"{src_path}[{a_idx}]"
                if not isinstance(anno, Mapping):
                    ctx.add_kept_unconvertible(
                        "firstPerson",
                        a_path,
                        anno,
                        "invalid_annotation_entry",
                        "meshAnnotation entry must be a JSON object.",
                    )
                    continue
                mesh_idx = anno.get("mesh")
                raw_flag = anno.get("firstPersonFlag")
                if not isinstance(raw_flag, str) or raw_flag not in flag_map:
                    ctx.add_kept_unconvertible(
                        "firstPerson",
                        a_path,
                        anno,
                        "unmapped_first_person_flag",
                        f"firstPersonFlag={raw_flag!r} is not in the mapping table.",
                    )
                    continue
                if not _is_int(mesh_idx) or int(mesh_idx) not in ctx.mesh_to_nodes:
                    ctx.add_kept_unconvertible(
                        "firstPerson",
                        a_path,
                        anno,
                        "mesh_index_has_no_referencing_node",
                        f"VRM 0.x meshAnnotations mesh={mesh_idx!r} has no referencing node in glTF nodes[].",
                    )
                    continue

                v1_type = flag_map[raw_flag]
                ref_nodes = ctx.mesh_to_nodes[int(mesh_idx)]
                for n_idx in ref_nodes:
                    out_annos.append({"node": n_idx, "type": v1_type})
                ctx.mark_rule("first_person_annotation_target", len(ref_nodes))
                ctx.add_converted(
                    "firstPerson",
                    a_path,
                    "VRMC_vrm.firstPerson.meshAnnotations",
                    "first_person_annotation_target",
                    f"Resolved mesh[{mesh_idx}] -> node(s) {ref_nodes}, '{raw_flag}' -> '{v1_type}'.",
                )
                for ek, ev in anno.items():
                    if ek not in ("mesh", "firstPersonFlag"):
                        ctx.add_kept_unconvertible(
                            "firstPerson",
                            f"{a_path}.{ek}",
                            ev,
                            "unmapped_first_person_annotation_field",
                            f"Unknown field '{ek}' on meshAnnotation is not in the mapping table.",
                        )
            v1_fp["meshAnnotations"] = out_annos
            continue

        if key == "firstPersonBoneOffset":
            converted_vec = _v0_vec3_to_v1(val, offset_scale)
            if converted_vec is None:
                ctx.add_kept_unconvertible(
                    "firstPerson",
                    src_path,
                    val,
                    "invalid_vec3_value",
                    "firstPersonBoneOffset must be an {x, y, z} numeric object.",
                )
                continue
            v1_look_at["offsetFromHeadBone"] = converted_vec
            ctx.mark_section("lookAt")
            ctx.mark_rule("first_person_offset_axis")
            ctx.add_converted(
                "firstPerson",
                src_path,
                "VRMC_vrm.lookAt.offsetFromHeadBone",
                "first_person_offset_axis",
                f"Converted Unity {{x,y,z}} -> glTF [x,y,z] with axis scale {offset_scale}.",
            )
            continue

        if key == "firstPersonBone":
            if _is_int(val) and (int(val) == -1 or (head_node is not None and int(val) == head_node)):
                ctx.add_converted(
                    "firstPerson",
                    src_path,
                    "VRMC_vrm.lookAt.offsetFromHeadBone",
                    "first_person_bone_head_implicit",
                    "VRM 1.0 anchors offsetFromHeadBone directly to the humanoid head bone.",
                )
            else:
                ctx.add_information_loss(
                    "firstPerson",
                    src_path,
                    "VRMC_vrm.lookAt.offsetFromHeadBone",
                    "first_person_bone_fixed_to_head_in_vrm1",
                    f"VRM 0.x firstPersonBone={val!r} differs from humanoid head ({head_node!r}); VRM 1.0 always anchors to head.",
                    val,
                    head_node,
                )
            continue

        if key == "lookAtTypeName":
            ctx.mark_section("lookAt")
            if isinstance(val, str) and val in look_type_map:
                v1_look_at["type"] = look_type_map[val]
                ctx.mark_rule("look_at_location_and_curve")
                ctx.add_converted(
                    "lookAt",
                    src_path,
                    "VRMC_vrm.lookAt.type",
                    "look_at_type_mapping",
                    f"Mapped '{val}' -> '{look_type_map[val]}'.",
                )
            else:
                ctx.add_kept_unconvertible(
                    "lookAt",
                    src_path,
                    val,
                    "unmapped_look_at_type",
                    f"lookAtTypeName={val!r} is not in the mapping table.",
                )
            continue

        if key in range_maps:
            ctx.mark_section("lookAt")
            target_rm_key = range_maps[key]
            if not isinstance(val, Mapping):
                ctx.add_kept_unconvertible(
                    "lookAt",
                    src_path,
                    val,
                    "invalid_range_map",
                    f"{src_path} must be a JSON object.",
                )
                continue
            rm_out: dict[str, Any] = {}
            for rk, rv in val.items():
                if rk in range_fields:
                    if _is_number(rv):
                        rm_out[range_fields[rk]] = _round_float(float(rv))
                    else:
                        ctx.add_kept_unconvertible(
                            "lookAt",
                            f"{src_path}.{rk}",
                            rv,
                            "invalid_range_map_value",
                            f"Expected finite number for '{src_path}.{rk}'.",
                        )
                elif rk == "curve":
                    if not _curves_close(rv, default_curve):
                        ctx.add_information_loss(
                            "lookAt",
                            f"{src_path}.curve",
                            f"VRMC_vrm.lookAt.{target_rm_key}",
                            "vrm1_lookat_curve_is_linear_only",
                            "VRM 1.0 lookAt range maps are linear only; non-linear VRM 0.x AnimationCurve cannot be represented.",
                            rv,
                            None,
                        )
                else:
                    ctx.add_kept_unconvertible(
                        "lookAt",
                        f"{src_path}.{rk}",
                        rv,
                        "unmapped_range_map_field",
                        f"Unknown field '{rk}' in {src_path} is not in the mapping table.",
                    )
            v1_look_at[target_rm_key] = rm_out
            ctx.mark_rule("look_at_location_and_curve")
            ctx.add_converted(
                "lookAt",
                src_path,
                f"VRMC_vrm.lookAt.{target_rm_key}",
                "look_at_location_and_curve",
            )
            continue

        ctx.add_kept_unconvertible(
            "firstPerson",
            src_path,
            val,
            "unmapped_first_person_field",
            f"VRM 0.x firstPerson field '{key}' is not in the mapping table.",
        )

    return v1_fp, v1_look_at


def _convert_expressions_v0_to_v1(
    v0_bsm: Mapping[str, Any], ctx: _ConversionContext
) -> dict[str, Any]:
    ctx.mark_section("expressions")
    cfg = ctx.mapping["expressions"]
    preset_map: dict[str, str] = cfg["preset_v0_to_v1"]
    custom_preset: str = str(cfg["v0_custom_preset_name"]).lower()
    non_eq: Mapping[str, Mapping[str, Any]] = cfg["non_equivalent_presets"]["v0_without_v1"]
    override_fields: list[str] = list(cfg["v1_override_fields"])
    default_override: str = str(cfg.get("v1_default_override_value", "none"))
    mat_color_map: dict[str, str] = cfg["material_color_property_v0_to_v1"]
    tex_st_prop: str = str(cfg["texture_transform_v0_property"])
    weight_scale = float(
        ctx.mapping["coordinate_and_unit_rules"]["expression_weight_scale"]["v0_to_v1_scale"]
    )

    for key, val in v0_bsm.items():
        if key != "blendShapeGroups":
            ctx.add_kept_unconvertible(
                "expressions",
                f"VRM.blendShapeMaster.{key}",
                val,
                "unmapped_blendshape_master_field",
                f"VRM 0.x blendShapeMaster field '{key}' is not in the mapping table.",
            )

    raw_groups = v0_bsm.get("blendShapeGroups")
    if raw_groups is None:
        return {}
    if not isinstance(raw_groups, list):
        ctx.add_kept_unconvertible(
            "expressions",
            "VRM.blendShapeMaster.blendShapeGroups",
            raw_groups,
            "invalid_field_type",
            "blendShapeGroups must be a list.",
        )
        return {}

    v1_preset: dict[str, dict[str, Any]] = {}
    v1_custom: dict[str, dict[str, Any]] = {}

    for g_idx, group in enumerate(raw_groups):
        g_path = f"VRM.blendShapeMaster.blendShapeGroups[{g_idx}]"
        if not isinstance(group, Mapping):
            ctx.add_kept_unconvertible(
                "expressions",
                g_path,
                group,
                "invalid_blendshape_group",
                "BlendShapeGroup entry must be a JSON object.",
            )
            continue

        raw_preset = group.get("presetName")
        norm_preset = raw_preset.strip().lower() if isinstance(raw_preset, str) else ""
        group_name = group.get("name")
        display_name = (
            group_name.strip()
            if isinstance(group_name, str) and group_name.strip()
            else f"custom_{g_idx}"
        )

        is_preset_target = False
        target_key: str
        downgrade_info: Mapping[str, Any] | None = None

        if norm_preset in preset_map:
            is_preset_target = True
            target_key = preset_map[norm_preset]
            if target_key in v1_preset:
                ctx.add_kept_unconvertible(
                    "expressions",
                    g_path,
                    group,
                    "duplicate_expression_preset",
                    f"Duplicate VRM 0.x preset '{raw_preset}' -> VRM 1.0 '{target_key}'; first entry kept.",
                )
                continue
        elif norm_preset == custom_preset:
            target_key = display_name
            if target_key in v1_custom:
                ctx.add_kept_unconvertible(
                    "expressions",
                    g_path,
                    group,
                    "duplicate_custom_expression",
                    f"Duplicate custom expression name '{target_key}'; first entry kept.",
                )
                continue
        elif norm_preset in non_eq:
            downgrade_info = non_eq[norm_preset]
            target_key = str(downgrade_info.get("custom_name") or display_name)
            if target_key in v1_custom:
                target_key = f"{target_key}_{g_idx}"
        else:
            ctx.add_kept_unconvertible(
                "expressions",
                g_path,
                group,
                "unmapped_expression_preset",
                f"VRM 0.x presetName={raw_preset!r} is not in the mapping table.",
            )
            continue

        target_path = (
            f"VRMC_vrm.expressions.preset.{target_key}"
            if is_preset_target
            else f"VRMC_vrm.expressions.custom.{target_key}"
        )

        morph_binds: list[dict[str, Any]] = []
        raw_binds = group.get("binds", [])
        if isinstance(raw_binds, list):
            for b_idx, bind in enumerate(raw_binds):
                b_path = f"{g_path}.binds[{b_idx}]"
                if not isinstance(bind, Mapping):
                    ctx.add_kept_unconvertible(
                        "expressions",
                        b_path,
                        bind,
                        "invalid_bind_entry",
                        "BlendShapeBind entry must be a JSON object.",
                    )
                    continue
                mesh_idx = bind.get("mesh")
                morph_idx = bind.get("index")
                weight = bind.get("weight")
                if not _is_int(mesh_idx) or int(mesh_idx) not in ctx.mesh_to_nodes:
                    ctx.add_kept_unconvertible(
                        "expressions",
                        b_path,
                        bind,
                        "bind_mesh_has_no_referencing_node",
                        f"BlendShapeBind mesh={mesh_idx!r} has no referencing node in glTF nodes[].",
                    )
                    continue
                if not _is_int(morph_idx) or int(morph_idx) < 0 or not _is_number(weight):
                    ctx.add_kept_unconvertible(
                        "expressions",
                        b_path,
                        bind,
                        "invalid_bind_fields",
                        f"BlendShapeBind has invalid index ({morph_idx!r}) or weight ({weight!r}).",
                    )
                    continue

                v1_weight = _round_float(float(weight) * weight_scale)
                ref_nodes = ctx.mesh_to_nodes[int(mesh_idx)]
                for n_idx in ref_nodes:
                    morph_binds.append(
                        {"node": n_idx, "index": int(morph_idx), "weight": v1_weight}
                    )
                ctx.mark_rule("expression_weight_scale", len(ref_nodes))
                for bk, bv in bind.items():
                    if bk not in ("mesh", "index", "weight"):
                        ctx.add_kept_unconvertible(
                            "expressions",
                            f"{b_path}.{bk}",
                            bv,
                            "unmapped_bind_field",
                            f"Unknown BlendShapeBind field '{bk}' is not in the mapping table.",
                        )
        elif raw_binds is not None:
            ctx.add_kept_unconvertible(
                "expressions",
                f"{g_path}.binds",
                raw_binds,
                "invalid_field_type",
                "BlendShapeGroup.binds must be a list.",
            )

        mat_color_binds: list[dict[str, Any]] = []
        tex_transform_binds: list[dict[str, Any]] = []
        raw_mat_vals = group.get("materialValues", [])
        if isinstance(raw_mat_vals, list):
            for m_idx, mv in enumerate(raw_mat_vals):
                m_path = f"{g_path}.materialValues[{m_idx}]"
                if not isinstance(mv, Mapping):
                    ctx.add_kept_unconvertible(
                        "expressions",
                        m_path,
                        mv,
                        "invalid_material_value_entry",
                        "materialValue entry must be a JSON object.",
                    )
                    continue
                mat_name = mv.get("materialName")
                prop_name = mv.get("propertyName")
                t_val = mv.get("targetValue")
                if not isinstance(mat_name, str) or mat_name not in ctx.mat_name_to_idx:
                    ctx.add_kept_unconvertible(
                        "expressions",
                        m_path,
                        mv,
                        "material_name_not_found",
                        f"materialName={mat_name!r} does not match any material in glTF materials[].",
                    )
                    continue
                mat_idx = ctx.mat_name_to_idx[mat_name]
                if prop_name == tex_st_prop:
                    if (
                        isinstance(t_val, list)
                        and len(t_val) == 4
                        and all(_is_number(x) for x in t_val)
                    ):
                        sx, sy, ox, oy = (float(x) for x in t_val)
                        oy_gltf = _round_float(1.0 - sy - oy)
                        tex_transform_binds.append(
                            {
                                "material": mat_idx,
                                "scale": [_round_float(sx), _round_float(sy)],
                                "offset": [_round_float(ox), oy_gltf],
                            }
                        )
                        ctx.mark_rule("expression_texture_transform_uv")
                    else:
                        ctx.add_kept_unconvertible(
                            "expressions",
                            m_path,
                            mv,
                            "invalid_texture_transform_value",
                            f"{tex_st_prop} targetValue must be a 4-number list [sx, sy, ox, oy].",
                        )
                elif isinstance(prop_name, str) and prop_name in mat_color_map:
                    if (
                        isinstance(t_val, list)
                        and len(t_val) == 4
                        and all(_is_number(x) for x in t_val)
                    ):
                        mat_color_binds.append(
                            {
                                "material": mat_idx,
                                "type": mat_color_map[prop_name],
                                "targetValue": [_round_float(float(x)) for x in t_val],
                            }
                        )
                    else:
                        ctx.add_kept_unconvertible(
                            "expressions",
                            m_path,
                            mv,
                            "invalid_color_target_value",
                            "materialValue targetValue must be a 4-number RGBA list.",
                        )
                else:
                    ctx.add_kept_unconvertible(
                        "expressions",
                        m_path,
                        mv,
                        "unmapped_material_property",
                        f"Material propertyName={prop_name!r} is not in the mapping table.",
                    )
        elif raw_mat_vals is not None:
            ctx.add_kept_unconvertible(
                "expressions",
                f"{g_path}.materialValues",
                raw_mat_vals,
                "invalid_field_type",
                "BlendShapeGroup.materialValues must be a list.",
            )

        expr_obj: dict[str, Any] = {
            "isBinary": bool(group.get("isBinary", False)),
            "morphTargetBinds": morph_binds,
        }
        if mat_color_binds:
            expr_obj["materialColorBinds"] = mat_color_binds
        if tex_transform_binds:
            expr_obj["textureTransformBinds"] = tex_transform_binds
        for ov_key in override_fields:
            expr_obj[ov_key] = default_override

        for gk, gv in group.items():
            if gk not in ("name", "presetName", "binds", "materialValues", "isBinary"):
                ctx.add_kept_unconvertible(
                    "expressions",
                    f"{g_path}.{gk}",
                    gv,
                    "unmapped_blendshape_group_field",
                    f"Unknown BlendShapeGroup field '{gk}' is not in the mapping table.",
                )

        if is_preset_target:
            v1_preset[target_key] = expr_obj
            ctx.add_converted(
                "expressions",
                g_path,
                target_path,
                "expression_preset_mapping",
                f"Mapped 0.x preset '{raw_preset}' -> 1.0 preset '{target_key}'.",
            )
        else:
            v1_custom[target_key] = expr_obj
            if downgrade_info is not None:
                ctx.add_information_loss(
                    "expressions",
                    g_path,
                    target_path,
                    str(downgrade_info.get("reason", "preset_downgraded_to_custom")),
                    str(downgrade_info.get("detail", f"Downgraded '{raw_preset}' to custom expression.")),
                    {"presetName": raw_preset, "name": group.get("name")},
                    {"custom": target_key},
                )
            else:
                ctx.add_converted(
                    "expressions",
                    g_path,
                    target_path,
                    "expression_custom_mapping",
                    f"Mapped 0.x custom group '{display_name}' -> 1.0 custom '{target_key}'.",
                )

    out_expr: dict[str, Any] = {}
    if v1_preset:
        out_expr["preset"] = v1_preset
    if v1_custom:
        out_expr["custom"] = v1_custom
    return out_expr


def _convert_springbone_v0_to_v1(
    v0_sec: Mapping[str, Any], ctx: _ConversionContext
) -> dict[str, Any]:
    ctx.mark_section("springBone")
    sb_cfg = ctx.mapping["springBone"]
    bg_fields: set[str] = set(sb_cfg["v0_bone_group_fields"].keys())
    bg_aliases: dict[str, str] = sb_cfg["v0_field_aliases"]
    unset_center = sb_cfg.get("v0_unset_center_value", -1)
    defaults = sb_cfg["default_joint_params"]
    axis_scale = ctx.vector_axis_scale("spring_bone_vector_axis")
    p_scales = ctx.mapping["coordinate_and_unit_rules"]["spring_bone_parameter_scale"]

    for key, val in v0_sec.items():
        if key not in ("boneGroups", "colliderGroups"):
            ctx.add_kept_unconvertible(
                "springBone",
                f"VRM.secondaryAnimation.{key}",
                val,
                "unmapped_secondary_animation_field",
                f"VRM 0.x secondaryAnimation field '{key}' is not in the mapping table.",
            )

    v1_colliders: list[dict[str, Any]] = []
    v1_collider_groups: list[dict[str, Any]] = []
    v0_cg_to_v1_cg: dict[int, int] = {}

    raw_cgs = v0_sec.get("colliderGroups", [])
    if isinstance(raw_cgs, list):
        for cg_idx, cg in enumerate(raw_cgs):
            cg_path = f"VRM.secondaryAnimation.colliderGroups[{cg_idx}]"
            if not isinstance(cg, Mapping):
                ctx.add_kept_unconvertible(
                    "springBone",
                    cg_path,
                    cg,
                    "invalid_collider_group",
                    "colliderGroup entry must be a JSON object.",
                )
                continue
            node_idx = cg.get("node")
            if not _is_int(node_idx) or int(node_idx) < 0:
                ctx.add_kept_unconvertible(
                    "springBone",
                    cg_path,
                    cg,
                    "invalid_collider_group_node",
                    f"colliderGroup has invalid node index {node_idx!r}.",
                )
                continue

            flat_indices: list[int] = []
            raw_cols = cg.get("colliders", [])
            if isinstance(raw_cols, list):
                for c_idx, col in enumerate(raw_cols):
                    c_path = f"{cg_path}.colliders[{c_idx}]"
                    if not isinstance(col, Mapping):
                        ctx.add_kept_unconvertible(
                            "springBone",
                            c_path,
                            col,
                            "invalid_collider_entry",
                            "Collider entry must be a JSON object.",
                        )
                        continue
                    offset_v1 = _v0_vec3_to_v1(col.get("offset", {"x": 0.0, "y": 0.0, "z": 0.0}), axis_scale)
                    radius = col.get("radius", 0.0)
                    if offset_v1 is None or not _is_number(radius):
                        ctx.add_kept_unconvertible(
                            "springBone",
                            c_path,
                            col,
                            "invalid_collider_geometry",
                            "Collider must have valid {x,y,z} offset and numeric radius.",
                        )
                        continue
                    flat_idx = len(v1_colliders)
                    v1_colliders.append(
                        {
                            "node": int(node_idx),
                            "shape": {
                                "sphere": {
                                    "offset": offset_v1,
                                    "radius": _round_float(float(radius)),
                                }
                            },
                        }
                    )
                    flat_indices.append(flat_idx)
                    ctx.mark_rule("spring_bone_vector_axis")
                    for ck, cv in col.items():
                        if ck not in ("offset", "radius"):
                            ctx.add_kept_unconvertible(
                                "springBone",
                                f"{c_path}.{ck}",
                                cv,
                                "unmapped_collider_field",
                                f"Unknown VRM 0.x collider field '{ck}' is not in the mapping table.",
                            )
            elif raw_cols is not None:
                ctx.add_kept_unconvertible(
                    "springBone",
                    f"{cg_path}.colliders",
                    raw_cols,
                    "invalid_field_type",
                    "colliderGroup.colliders must be a list.",
                )

            node_name = (
                str(ctx.nodes[int(node_idx)].get("name", ""))
                if 0 <= int(node_idx) < len(ctx.nodes)
                else ""
            )
            cg_name = node_name or f"colliderGroup_{cg_idx}"
            v1_cg_idx = len(v1_collider_groups)
            v1_collider_groups.append({"name": cg_name, "colliders": flat_indices})
            v0_cg_to_v1_cg[cg_idx] = v1_cg_idx
            ctx.add_converted(
                "springBone",
                cg_path,
                f"VRMC_springBone.colliderGroups[{v1_cg_idx}]",
                "spring_bone_collider_group",
                f"Flattened {len(flat_indices)} sphere collider(s) on node {node_idx}.",
            )
            for cgk, cgv in cg.items():
                if cgk not in ("node", "colliders"):
                    ctx.add_kept_unconvertible(
                        "springBone",
                        f"{cg_path}.{cgk}",
                        cgv,
                        "unmapped_collider_group_field",
                        f"Unknown VRM 0.x colliderGroup field '{cgk}' is not in the mapping table.",
                    )
    elif raw_cgs is not None:
        ctx.add_kept_unconvertible(
            "springBone",
            "VRM.secondaryAnimation.colliderGroups",
            raw_cgs,
            "invalid_field_type",
            "colliderGroups must be a list.",
        )

    v1_springs: list[dict[str, Any]] = []
    raw_bgs = v0_sec.get("boneGroups", [])
    if isinstance(raw_bgs, list):
        for bg_idx, bg in enumerate(raw_bgs):
            bg_path = f"VRM.secondaryAnimation.boneGroups[{bg_idx}]"
            if not isinstance(bg, Mapping):
                ctx.add_kept_unconvertible(
                    "springBone",
                    bg_path,
                    bg,
                    "invalid_bone_group",
                    "boneGroup entry must be a JSON object.",
                )
                continue

            canonical_bg: dict[str, Any] = {}
            for k, v in bg.items():
                ck = bg_aliases.get(k, k)
                if ck in bg_fields:
                    if ck not in canonical_bg or k == ck:
                        canonical_bg[ck] = v
                else:
                    ctx.add_kept_unconvertible(
                        "springBone",
                        f"{bg_path}.{k}",
                        v,
                        "unmapped_springbone_field",
                        f"Unknown VRM 0.x boneGroup field '{k}' is not in the mapping table.",
                    )

            raw_bones = canonical_bg.get("bones", [])
            if not isinstance(raw_bones, list) or len(raw_bones) == 0:
                ctx.add_kept_unconvertible(
                    "springBone",
                    bg_path,
                    bg,
                    "empty_bone_group_bones",
                    "VRM 0.x boneGroup has no valid root bones to convert into VRMC_springBone.springs.",
                )
                continue

            raw_stiff = canonical_bg.get("stiffiness", defaults["stiffness"])
            raw_drag = canonical_bg.get("dragForce", defaults["dragForce"])
            raw_gpow = canonical_bg.get("gravityPower", defaults["gravityPower"])
            raw_hrad = canonical_bg.get("hitRadius", defaults["hitRadius"])
            raw_gdir = canonical_bg.get("gravityDir")

            if raw_gdir is None:
                gdir_v1 = list(defaults["gravityDir"])
            else:
                gdir_v1 = _v0_vec3_to_v1(raw_gdir, axis_scale)
                if gdir_v1 is None:
                    ctx.add_kept_unconvertible(
                        "springBone",
                        f"{bg_path}.gravityDir",
                        raw_gdir,
                        "invalid_vec3_value",
                        "gravityDir must be an {x, y, z} numeric object; using default.",
                    )
                    gdir_v1 = list(defaults["gravityDir"])
                else:
                    ctx.mark_rule("spring_bone_vector_axis")

            stiffness = _round_float(
                float(raw_stiff if _is_number(raw_stiff) else defaults["stiffness"])
                * float(p_scales["stiffness_v0_to_v1_scale"])
            )
            drag_force = _round_float(
                float(raw_drag if _is_number(raw_drag) else defaults["dragForce"])
                * float(p_scales["drag_force_v0_to_v1_scale"])
            )
            gravity_power = _round_float(
                float(raw_gpow if _is_number(raw_gpow) else defaults["gravityPower"])
                * float(p_scales["gravity_power_v0_to_v1_scale"])
            )
            hit_radius = _round_float(
                float(raw_hrad if _is_number(raw_hrad) else defaults["hitRadius"])
                * float(p_scales["hit_radius_v0_to_v1_scale"])
            )
            ctx.mark_rule("spring_bone_parameter_scale")

            mapped_cgs: list[int] = []
            raw_bg_cgs = canonical_bg.get("colliderGroups", [])
            if isinstance(raw_bg_cgs, list):
                for ref_i, cg_ref in enumerate(raw_bg_cgs):
                    if _is_int(cg_ref) and int(cg_ref) in v0_cg_to_v1_cg:
                        mapped_cgs.append(v0_cg_to_v1_cg[int(cg_ref)])
                    else:
                        ctx.add_kept_unconvertible(
                            "springBone",
                            f"{bg_path}.colliderGroups[{ref_i}]",
                            cg_ref,
                            "collider_group_index_out_of_range",
                            f"boneGroup references unknown colliderGroup index {cg_ref!r}.",
                        )

            comment = str(canonical_bg.get("comment", ""))
            center_raw = canonical_bg.get("center", unset_center)
            center_v1 = (
                int(center_raw)
                if _is_int(center_raw) and int(center_raw) != unset_center and int(center_raw) >= 0
                else None
            )

            all_chains: list[list[int]] = []
            for b_i, root_node in enumerate(raw_bones):
                if not _is_int(root_node) or int(root_node) < 0:
                    ctx.add_kept_unconvertible(
                        "springBone",
                        f"{bg_path}.bones[{b_i}]",
                        root_node,
                        "invalid_bone_index",
                        f"Invalid root bone index {root_node!r}.",
                    )
                    continue
                chains = _collect_node_chains(ctx.nodes, int(root_node))
                all_chains.extend(chains)

            for sub_i, chain in enumerate(all_chains):
                sp_idx = len(v1_springs)
                sp_name = (
                    comment
                    if len(all_chains) == 1
                    else (f"{comment}_{sub_i}" if comment else f"spring_{bg_idx}_{sub_i}")
                )
                joints = [
                    {
                        "node": n_idx,
                        "hitRadius": hit_radius,
                        "stiffness": stiffness,
                        "gravityPower": gravity_power,
                        "gravityDir": list(gdir_v1),
                        "dragForce": drag_force,
                    }
                    for n_idx in chain
                ]
                spring_obj: dict[str, Any] = {
                    "name": sp_name,
                    "joints": joints,
                }
                if mapped_cgs:
                    spring_obj["colliderGroups"] = list(mapped_cgs)
                if center_v1 is not None:
                    spring_obj["center"] = center_v1
                v1_springs.append(spring_obj)
                ctx.add_converted(
                    "springBone",
                    bg_path,
                    f"VRMC_springBone.springs[{sp_idx}]",
                    "spring_bone_group_to_spring",
                    f"Expanded root node {chain[0]} -> {len(joints)} joint(s).",
                )
    elif raw_bgs is not None:
        ctx.add_kept_unconvertible(
            "springBone",
            "VRM.secondaryAnimation.boneGroups",
            raw_bgs,
            "invalid_field_type",
            "boneGroups must be a list.",
        )

    sb_ver = ctx.mapping["extensions"]["vrm1"]["spring_bone_default_spec_version"]
    return {
        "specVersion": sb_ver,
        "colliders": v1_colliders,
        "colliderGroups": v1_collider_groups,
        "springs": v1_springs,
    }


# ---------------------------------------------------------------------------
# Section converters: 1.0 -> 0.x
# ---------------------------------------------------------------------------


def _convert_meta_v1_to_v0(
    v1_meta: Mapping[str, Any], ctx: _ConversionContext
) -> dict[str, Any]:
    ctx.mark_section("meta")
    cfg = ctx.mapping["meta"]
    scalar_v1_to_v0 = {v: k for k, v in cfg["v0_to_v1_scalar_fields"].items()}
    list_v1_to_v0 = {
        str(spec["v1_field"]): (v0_key, str(spec.get("join_separator", ", ")))
        for v0_key, spec in cfg["v0_string_to_v1_list_fields"].items()
    }
    thumb_cfg = cfg["thumbnail_field"]
    allowed_v1_to_v0 = {v: k for k, v in cfg["allowed_user_v0_to_v1"].items()}
    bool_to_allow = {bool(v): k for k, v in cfg["allow_disallow_v0_to_bool"].items()}
    bool_perm_v1_to_v0 = {v: k for k, v in cfg["boolean_permission_fields"].items()}
    comm_cfg = cfg["commercial_usage"]
    lic_map: Mapping[str, Mapping[str, Any]] = cfg["license_v0_to_v1"]
    default_v1_url: str = str(cfg["default_v1_license_url"])
    v1_only: Mapping[str, Mapping[str, Any]] = cfg["v1_only_fields"]

    v0_meta: dict[str, Any] = {}
    license_fields_seen: dict[str, Any] = {}
    license_flag_keys = {"licenseUrl", "allowRedistribution", "modification", "creditNotation"}

    for key, value in v1_meta.items():
        src_path = f"VRMC_vrm.meta.{key}"

        if key in scalar_v1_to_v0:
            v0_key = scalar_v1_to_v0[key]
            v0_meta[v0_key] = copy.deepcopy(value)
            ctx.add_converted("meta", src_path, f"VRM.meta.{v0_key}", "meta_scalar")
            continue

        if key in list_v1_to_v0:
            v0_key, sep = list_v1_to_v0[key]
            if isinstance(value, list) and all(isinstance(x, str) for x in value):
                joined = sep.join(value)
                v0_meta[v0_key] = joined
                if len(value) > 1:
                    ctx.add_information_loss(
                        "meta",
                        src_path,
                        f"VRM.meta.{v0_key}",
                        "multiple_values_joined_to_single_string",
                        f"VRM 0.x meta.{v0_key} is a single string; joined {len(value)} entries with {sep!r}.",
                        value,
                        joined,
                    )
                else:
                    ctx.add_converted(
                        "meta", src_path, f"VRM.meta.{v0_key}", "meta_list_to_string"
                    )
            else:
                ctx.add_kept_unconvertible(
                    "meta",
                    src_path,
                    value,
                    "invalid_field_type",
                    f"Expected list of strings for '{src_path}'.",
                )
            continue

        if key == thumb_cfg["v1_field"]:
            v0_thumb_key = str(thumb_cfg["v0_field"])
            if _is_int(value) and int(value) in ctx.img_to_tex:
                tex_idx = ctx.img_to_tex[int(value)]
                v0_meta[v0_thumb_key] = tex_idx
                ctx.add_converted(
                    "meta",
                    src_path,
                    f"VRM.meta.{v0_thumb_key}",
                    "meta_image_to_texture",
                    f"Resolved glTF image[{value}] -> texture[{tex_idx}].",
                )
            else:
                ctx.add_kept_unconvertible(
                    "meta",
                    src_path,
                    value,
                    "thumbnail_image_has_no_texture_entry",
                    f"VRM 1.0 meta.thumbnailImage={value!r} is not referenced by any glTF textures[].source.",
                )
            continue

        if key == "avatarPermission":
            if isinstance(value, str) and value in allowed_v1_to_v0:
                v0_meta["allowedUserName"] = allowed_v1_to_v0[value]
                ctx.add_converted(
                    "meta", src_path, "VRM.meta.allowedUserName", "meta_allowed_user"
                )
            else:
                ctx.add_kept_unconvertible(
                    "meta",
                    src_path,
                    value,
                    "unmapped_enum_value",
                    f"avatarPermission={value!r} is not in the mapping table.",
                )
            continue

        if key in bool_perm_v1_to_v0:
            v0_key = bool_perm_v1_to_v0[key]
            if isinstance(value, bool):
                v0_meta[v0_key] = bool_to_allow[value]
                ctx.add_converted(
                    "meta", src_path, f"VRM.meta.{v0_key}", "meta_allow_disallow"
                )
            else:
                ctx.add_kept_unconvertible(
                    "meta",
                    src_path,
                    value,
                    "invalid_field_type",
                    f"Expected bool for '{src_path}', got {type(value).__name__}.",
                )
            continue

        if key == comm_cfg["v1_field"]:
            v0_comm_key = str(comm_cfg["v0_field"])
            v1_to_v0_comm = comm_cfg["v1_to_v0"]
            lossy_vals = set(comm_cfg.get("lossy_v1_to_v0_values", []))
            if isinstance(value, str) and value in v1_to_v0_comm:
                v0_val = v1_to_v0_comm[value]
                v0_meta[v0_comm_key] = v0_val
                if value in lossy_vals:
                    ctx.add_information_loss(
                        "meta",
                        src_path,
                        f"VRM.meta.{v0_comm_key}",
                        "commercial_usage_granularity_loss",
                        f"VRM 0.x only supports binary Allow/Disallow; '{value}' collapsed to '{v0_val}'.",
                        value,
                        v0_val,
                    )
                else:
                    ctx.add_converted(
                        "meta",
                        src_path,
                        f"VRM.meta.{v0_comm_key}",
                        "meta_commercial_usage",
                    )
            else:
                ctx.add_kept_unconvertible(
                    "meta",
                    src_path,
                    value,
                    "unmapped_enum_value",
                    f"commercialUsage={value!r} is not in the mapping table.",
                )
            continue

        if key in license_flag_keys:
            license_fields_seen[key] = value
            continue

        if key in v1_only:
            info = v1_only[key]
            ctx.add_kept_unconvertible(
                "meta",
                src_path,
                value,
                str(info.get("reason", "no_vrm0_equivalent_field")),
                str(info.get("detail", f"VRM 1.0 meta field '{key}' has no VRM 0.x equivalent.")),
            )
            continue

        ctx.add_kept_unconvertible(
            "meta",
            src_path,
            value,
            "unmapped_meta_field",
            f"VRM 1.0 meta field '{key}' is not in the mapping table.",
        )

    if license_fields_seen:
        lic_url = license_fields_seen.get("licenseUrl")
        matched_name: str | None = None

        if isinstance(lic_url, str) and lic_url != default_v1_url:
            for lname, lspec in lic_map.items():
                if lspec.get("licenseUrl") == lic_url:
                    matched_name = lname
                    break

        if matched_name is not None:
            v0_meta["licenseName"] = matched_name
            spec = lic_map[matched_name]
            mismatched = {
                fk: license_fields_seen[fk]
                for fk in ("allowRedistribution", "modification", "creditNotation")
                if fk in license_fields_seen and license_fields_seen[fk] != spec.get(fk)
            }
            if mismatched:
                ctx.add_information_loss(
                    "meta",
                    "VRMC_vrm.meta.license",
                    "VRM.meta.licenseName",
                    "vrm1_license_flags_compressed_to_license_name",
                    f"VRM 1.0 fine-grained license flags differ from '{matched_name}' preset.",
                    license_fields_seen,
                    matched_name,
                )
            else:
                ctx.add_converted(
                    "meta",
                    "VRMC_vrm.meta.licenseUrl",
                    "VRM.meta.licenseName",
                    "meta_license_preset",
                    f"Matched licenseUrl '{lic_url}' -> VRM 0.x licenseName '{matched_name}'.",
                )
        elif lic_url in (None, default_v1_url):
            other_url = v0_meta.get("otherLicenseUrl")
            allow_red = license_fields_seen.get("allowRedistribution")
            mod_val = license_fields_seen.get("modification")
            cred_val = license_fields_seen.get("creditNotation")
            if isinstance(other_url, str) and other_url.strip():
                v0_meta["licenseName"] = "Other"
                other_spec = lic_map.get("Other", {})
                mismatched = {
                    fk: license_fields_seen[fk]
                    for fk in ("allowRedistribution", "modification", "creditNotation")
                    if fk in license_fields_seen and license_fields_seen[fk] != other_spec.get(fk)
                }
                if mismatched:
                    ctx.add_information_loss(
                        "meta",
                        "VRMC_vrm.meta.license",
                        "VRM.meta.licenseName",
                        "vrm1_license_flags_compressed_to_license_name",
                        "VRM 1.0 fine-grained license flags cannot be fully represented under VRM 0.x licenseName='Other'.",
                        license_fields_seen,
                        "Other",
                    )
                else:
                    ctx.add_converted(
                        "meta",
                        "VRMC_vrm.meta.licenseUrl",
                        "VRM.meta.licenseName",
                        "meta_license_preset",
                        "Mapped VRM 1.0 license with otherLicenseUrl -> VRM 0.x licenseName 'Other'.",
                    )
            elif (
                allow_red in (None, False)
                and mod_val in (None, "prohibited")
                and cred_val in (None, "required")
            ):
                v0_meta["licenseName"] = "Redistribution_Prohibited"
                ctx.add_converted(
                    "meta",
                    "VRMC_vrm.meta.licenseUrl",
                    "VRM.meta.licenseName",
                    "meta_license_preset",
                    "Mapped VRM 1.0 license -> VRM 0.x 'Redistribution_Prohibited'.",
                )
            else:
                v0_meta["licenseName"] = "Other"
                ctx.add_information_loss(
                    "meta",
                    "VRMC_vrm.meta.license",
                    "VRM.meta.licenseName",
                    "vrm1_license_flags_not_losslessly_representable_in_vrm0",
                    "VRM 1.0 combination of allowRedistribution/modification/creditNotation has no exact VRM 0.x licenseName.",
                    license_fields_seen,
                    "Other",
                )
        else:
            v0_meta["licenseName"] = "Other"
            if "otherLicenseUrl" not in v0_meta or not str(v0_meta["otherLicenseUrl"]).strip():
                v0_meta["otherLicenseUrl"] = lic_url
                ctx.add_converted(
                    "meta",
                    "VRMC_vrm.meta.licenseUrl",
                    "VRM.meta.otherLicenseUrl",
                    "meta_custom_license_url",
                    "Mapped custom VRM 1.0 licenseUrl to VRM 0.x licenseName='Other' + otherLicenseUrl.",
                )
            elif v0_meta["otherLicenseUrl"] != lic_url:
                ctx.add_information_loss(
                    "meta",
                    "VRMC_vrm.meta.licenseUrl",
                    "VRM.meta.otherLicenseUrl",
                    "license_url_conflict_with_other_license_url",
                    "Both custom licenseUrl and otherLicenseUrl were present; kept otherLicenseUrl in VRM 0.x.",
                    license_fields_seen,
                    {"licenseName": "Other", "otherLicenseUrl": v0_meta["otherLicenseUrl"]},
                )

    return v0_meta


def _convert_humanoid_v1_to_v0(
    v1_humanoid: Mapping[str, Any], ctx: _ConversionContext
) -> dict[str, Any]:
    ctx.mark_section("humanoid")
    cfg = ctx.mapping["humanoid"]
    bone_v1_to_v0 = {v: k for k, v in cfg["v0_to_v1_bone_names"].items()}

    v0_bones: list[dict[str, Any]] = []
    raw_bones = v1_humanoid.get("humanBones")
    if isinstance(raw_bones, Mapping):
        for v1_bone, spec in raw_bones.items():
            src_path = f"VRMC_vrm.humanoid.humanBones.{v1_bone}"
            if v1_bone not in bone_v1_to_v0:
                ctx.add_kept_unconvertible(
                    "humanoid",
                    src_path,
                    spec,
                    "unmapped_humanoid_bone",
                    f"VRM 1.0 humanoid bone '{v1_bone}' is not in the mapping table.",
                )
                continue
            if not isinstance(spec, Mapping) or not _is_int(spec.get("node")) or int(spec["node"]) < 0:
                ctx.add_kept_unconvertible(
                    "humanoid",
                    src_path,
                    spec,
                    "invalid_human_bone_entry",
                    f"VRM 1.0 humanoid bone '{v1_bone}' must have a non-negative integer 'node'.",
                )
                continue

            v0_bone = bone_v1_to_v0[v1_bone]
            out_idx = len(v0_bones)
            v0_bones.append(
                {
                    "bone": v0_bone,
                    "node": int(spec["node"]),
                    "useDefaultValues": True,
                }
            )
            note = (
                f"Renamed thumb bone '{v1_bone}' -> '{v0_bone}'."
                if v1_bone != v0_bone
                else ""
            )
            ctx.add_converted(
                "humanoid",
                src_path,
                f"VRM.humanoid.humanBones[{out_idx}]",
                "humanoid_bone_mapping",
                note,
            )
            for ek, ev in spec.items():
                if ek != "node":
                    ctx.add_kept_unconvertible(
                        "humanoid",
                        f"{src_path}.{ek}",
                        ev,
                        "unmapped_humanoid_bone_field",
                        f"Unknown VRM 1.0 humanoid bone field '{ek}' is not in the mapping table.",
                    )
    elif raw_bones is not None:
        ctx.add_kept_unconvertible(
            "humanoid",
            "VRMC_vrm.humanoid.humanBones",
            raw_bones,
            "invalid_field_type",
            "VRMC_vrm.humanoid.humanBones must be an object.",
        )

    for key, val in v1_humanoid.items():
        if key != "humanBones":
            ctx.add_kept_unconvertible(
                "humanoid",
                f"VRMC_vrm.humanoid.{key}",
                val,
                "unmapped_humanoid_field",
                f"VRM 1.0 humanoid field '{key}' is not in the mapping table.",
            )

    v0_humanoid: dict[str, Any] = {"humanBones": v0_bones}
    for mk, mv in cfg.get("v0_default_mecanim_settings", {}).items():
        v0_humanoid[mk] = copy.deepcopy(mv)
    return v0_humanoid


def _convert_first_person_and_look_at_v1_to_v0(
    v1_fp: Mapping[str, Any] | None,
    v1_look_at: Mapping[str, Any] | None,
    head_node: int | None,
    ctx: _ConversionContext,
) -> dict[str, Any]:
    fp_cfg = ctx.mapping["firstPerson"]
    flag_v1_to_v0 = {v: k for k, v in fp_cfg["flag_v0_to_v1"].items()}
    look_type_v1_to_v0 = {v: k for k, v in fp_cfg["look_at_type_v0_to_v1"].items()}
    rm_v1_to_v0 = {v: k for k, v in fp_cfg["look_at_range_maps_v0_to_v1"].items()}
    rm_fields_v1_to_v0 = {v: k for k, v in fp_cfg["range_map_fields_v0_to_v1"].items()}
    default_curve: list[float] = list(fp_cfg["v0_default_linear_curve"])
    offset_scale = ctx.vector_axis_scale("first_person_offset_axis")

    v0_fp: dict[str, Any] = {}
    if head_node is not None:
        v0_fp["firstPersonBone"] = head_node
    else:
        v0_fp["firstPersonBone"] = -1

    if v1_fp is not None:
        ctx.mark_section("firstPerson")
        for key, val in v1_fp.items():
            src_path = f"VRMC_vrm.firstPerson.{key}"
            if key == "meshAnnotations":
                if not isinstance(val, list):
                    ctx.add_kept_unconvertible(
                        "firstPerson",
                        src_path,
                        val,
                        "invalid_field_type",
                        "VRMC_vrm.firstPerson.meshAnnotations must be a list.",
                    )
                    continue
                out_annos: list[dict[str, Any]] = []
                seen_mesh_flags: dict[int, str] = {}
                for a_idx, anno in enumerate(val):
                    a_path = f"{src_path}[{a_idx}]"
                    if not isinstance(anno, Mapping):
                        ctx.add_kept_unconvertible(
                            "firstPerson",
                            a_path,
                            anno,
                            "invalid_annotation_entry",
                            "meshAnnotation entry must be a JSON object.",
                        )
                        continue
                    node_idx = anno.get("node")
                    raw_type = anno.get("type")
                    if not isinstance(raw_type, str) or raw_type not in flag_v1_to_v0:
                        ctx.add_kept_unconvertible(
                            "firstPerson",
                            a_path,
                            anno,
                            "unmapped_first_person_flag",
                            f"firstPerson type={raw_type!r} is not in the mapping table.",
                        )
                        continue
                    if not _is_int(node_idx) or int(node_idx) not in ctx.node_to_mesh:
                        ctx.add_kept_unconvertible(
                            "firstPerson",
                            a_path,
                            anno,
                            "node_has_no_mesh_index",
                            f"VRM 1.0 meshAnnotation node={node_idx!r} has no 'mesh' reference in glTF nodes[].",
                        )
                        continue

                    mesh_idx = ctx.node_to_mesh[int(node_idx)]
                    v0_flag = flag_v1_to_v0[raw_type]
                    ctx.mark_rule("first_person_annotation_target")
                    if mesh_idx in seen_mesh_flags:
                        if seen_mesh_flags[mesh_idx] == v0_flag:
                            ctx.add_converted(
                                "firstPerson",
                                a_path,
                                "VRM.firstPerson.meshAnnotations",
                                "first_person_annotation_target",
                                f"Deduplicated node[{node_idx}] sharing mesh[{mesh_idx}] with identical flag '{v0_flag}'.",
                            )
                        else:
                            ctx.add_information_loss(
                                "firstPerson",
                                a_path,
                                "VRM.firstPerson.meshAnnotations",
                                "per_node_annotation_collapsed_to_per_mesh",
                                f"Nodes sharing mesh[{mesh_idx}] had conflicting firstPerson types ('{seen_mesh_flags[mesh_idx]}' vs '{v0_flag}'); VRM 0.x is per-mesh only.",
                                anno,
                                {"mesh": mesh_idx, "firstPersonFlag": seen_mesh_flags[mesh_idx]},
                            )
                    else:
                        seen_mesh_flags[mesh_idx] = v0_flag
                        out_annos.append({"mesh": mesh_idx, "firstPersonFlag": v0_flag})
                        ctx.add_converted(
                            "firstPerson",
                            a_path,
                            "VRM.firstPerson.meshAnnotations",
                            "first_person_annotation_target",
                            f"Resolved node[{node_idx}] -> mesh[{mesh_idx}], '{raw_type}' -> '{v0_flag}'.",
                        )

                    for ek, ev in anno.items():
                        if ek not in ("node", "type"):
                            ctx.add_kept_unconvertible(
                                "firstPerson",
                                f"{a_path}.{ek}",
                                ev,
                                "unmapped_first_person_annotation_field",
                                f"Unknown field '{ek}' on VRM 1.0 meshAnnotation is not in the mapping table.",
                            )
                v0_fp["meshAnnotations"] = out_annos
            else:
                ctx.add_kept_unconvertible(
                    "firstPerson",
                    src_path,
                    val,
                    "unmapped_first_person_field",
                    f"VRM 1.0 firstPerson field '{key}' is not in the mapping table.",
                )

    if v1_look_at is not None:
        ctx.mark_section("lookAt")
        ctx.mark_section("firstPerson")
        for key, val in v1_look_at.items():
            src_path = f"VRMC_vrm.lookAt.{key}"

            if key == "offsetFromHeadBone":
                v0_vec = _v1_vec3_to_v0(val, offset_scale)
                if v0_vec is None:
                    ctx.add_kept_unconvertible(
                        "lookAt",
                        src_path,
                        val,
                        "invalid_vec3_value",
                        "offsetFromHeadBone must be a 3-number array [x, y, z].",
                    )
                    continue
                v0_fp["firstPersonBoneOffset"] = v0_vec
                ctx.mark_rule("first_person_offset_axis")
                ctx.add_converted(
                    "firstPerson",
                    src_path,
                    "VRM.firstPerson.firstPersonBoneOffset",
                    "first_person_offset_axis",
                    f"Converted glTF [x,y,z] -> Unity {{x,y,z}} with axis scale {offset_scale}.",
                )
                continue

            if key == "type":
                if isinstance(val, str) and val in look_type_v1_to_v0:
                    v0_fp["lookAtTypeName"] = look_type_v1_to_v0[val]
                    ctx.mark_rule("look_at_location_and_curve")
                    ctx.add_converted(
                        "lookAt",
                        src_path,
                        "VRM.firstPerson.lookAtTypeName",
                        "look_at_type_mapping",
                        f"Mapped '{val}' -> '{look_type_v1_to_v0[val]}'.",
                    )
                else:
                    ctx.add_kept_unconvertible(
                        "lookAt",
                        src_path,
                        val,
                        "unmapped_look_at_type",
                        f"lookAt.type={val!r} is not in the mapping table.",
                    )
                continue

            if key in rm_v1_to_v0:
                target_rm_key = rm_v1_to_v0[key]
                if not isinstance(val, Mapping):
                    ctx.add_kept_unconvertible(
                        "lookAt",
                        src_path,
                        val,
                        "invalid_range_map",
                        f"{src_path} must be a JSON object.",
                    )
                    continue
                rm_out: dict[str, Any] = {"curve": list(default_curve)}
                for rk, rv in val.items():
                    if rk in rm_fields_v1_to_v0:
                        if _is_number(rv):
                            rm_out[rm_fields_v1_to_v0[rk]] = _round_float(float(rv))
                        else:
                            ctx.add_kept_unconvertible(
                                "lookAt",
                                f"{src_path}.{rk}",
                                rv,
                                "invalid_range_map_value",
                                f"Expected finite number for '{src_path}.{rk}'.",
                            )
                    else:
                        ctx.add_kept_unconvertible(
                            "lookAt",
                            f"{src_path}.{rk}",
                            rv,
                            "unmapped_range_map_field",
                            f"Unknown field '{rk}' in {src_path} is not in the mapping table.",
                        )
                v0_fp[target_rm_key] = rm_out
                ctx.mark_rule("look_at_location_and_curve")
                ctx.add_converted(
                    "lookAt",
                    src_path,
                    f"VRM.firstPerson.{target_rm_key}",
                    "look_at_location_and_curve",
                )
                continue

            ctx.add_kept_unconvertible(
                "lookAt",
                src_path,
                val,
                "unmapped_look_at_field",
                f"VRM 1.0 lookAt field '{key}' is not in the mapping table.",
            )

    return v0_fp


def _convert_single_expression_v1_to_v0(
    src_path: str,
    expr: Any,
    v0_preset: str,
    group_name: str,
    ctx: _ConversionContext,
) -> dict[str, Any] | None:
    cfg = ctx.mapping["expressions"]
    override_fields: set[str] = set(cfg["v1_override_fields"])
    default_override: str = str(cfg.get("v1_default_override_value", "none"))
    mat_color_v1_to_v0 = {v: k for k, v in cfg["material_color_property_v0_to_v1"].items()}
    tex_st_prop: str = str(cfg["texture_transform_v0_property"])
    weight_scale = float(
        ctx.mapping["coordinate_and_unit_rules"]["expression_weight_scale"]["v1_to_v0_scale"]
    )

    if not isinstance(expr, Mapping):
        ctx.add_kept_unconvertible(
            "expressions",
            src_path,
            expr,
            "invalid_expression_entry",
            "VRM 1.0 expression entry must be a JSON object.",
        )
        return None

    v0_binds: list[dict[str, Any]] = []
    seen_binds: dict[tuple[int, int], float] = {}
    raw_binds = expr.get("morphTargetBinds", [])
    if isinstance(raw_binds, list):
        for b_idx, bind in enumerate(raw_binds):
            b_path = f"{src_path}.morphTargetBinds[{b_idx}]"
            if not isinstance(bind, Mapping):
                ctx.add_kept_unconvertible(
                    "expressions",
                    b_path,
                    bind,
                    "invalid_bind_entry",
                    "morphTargetBind entry must be a JSON object.",
                )
                continue
            node_idx = bind.get("node")
            morph_idx = bind.get("index")
            weight = bind.get("weight")
            if not _is_int(node_idx) or int(node_idx) not in ctx.node_to_mesh:
                ctx.add_kept_unconvertible(
                    "expressions",
                    b_path,
                    bind,
                    "bind_node_has_no_mesh_index",
                    f"morphTargetBind node={node_idx!r} has no 'mesh' reference in glTF nodes[].",
                )
                continue
            if not _is_int(morph_idx) or int(morph_idx) < 0 or not _is_number(weight):
                ctx.add_kept_unconvertible(
                    "expressions",
                    b_path,
                    bind,
                    "invalid_bind_fields",
                    f"morphTargetBind has invalid index ({morph_idx!r}) or weight ({weight!r}).",
                )
                continue
            mesh_idx = ctx.node_to_mesh[int(node_idx)]
            v0_weight = _round_float(float(weight) * weight_scale)
            ctx.mark_rule("expression_weight_scale")

            bind_key = (mesh_idx, int(morph_idx))
            if bind_key in seen_binds:
                if abs(seen_binds[bind_key] - v0_weight) > _FLOAT_EPS:
                    ctx.add_information_loss(
                        "expressions",
                        b_path,
                        "VRM.blendShapeMaster.blendShapeGroups",
                        "per_node_morph_bind_conflict",
                        f"Multiple nodes referencing mesh[{mesh_idx}] target[{morph_idx}] had different weights ({seen_binds[bind_key]} vs {v0_weight}).",
                        bind,
                        {"mesh": mesh_idx, "index": int(morph_idx), "weight": seen_binds[bind_key]},
                    )
            else:
                seen_binds[bind_key] = v0_weight
                v0_binds.append(
                    {"mesh": mesh_idx, "index": int(morph_idx), "weight": v0_weight}
                )
            for bk, bv in bind.items():
                if bk not in ("node", "index", "weight"):
                    ctx.add_kept_unconvertible(
                        "expressions",
                        f"{b_path}.{bk}",
                        bv,
                        "unmapped_bind_field",
                        f"Unknown morphTargetBind field '{bk}' is not in the mapping table.",
                    )
    elif raw_binds is not None:
        ctx.add_kept_unconvertible(
            "expressions",
            f"{src_path}.morphTargetBinds",
            raw_binds,
            "invalid_field_type",
            "morphTargetBinds must be a list.",
        )

    v0_mat_vals: list[dict[str, Any]] = []
    raw_mcbs = expr.get("materialColorBinds", [])
    if isinstance(raw_mcbs, list):
        for m_idx, mcb in enumerate(raw_mcbs):
            m_path = f"{src_path}.materialColorBinds[{m_idx}]"
            if not isinstance(mcb, Mapping):
                ctx.add_kept_unconvertible(
                    "expressions",
                    m_path,
                    mcb,
                    "invalid_material_color_bind",
                    "materialColorBind entry must be a JSON object.",
                )
                continue
            mat_idx = mcb.get("material")
            btype = mcb.get("type")
            tval = mcb.get("targetValue")
            if not _is_int(mat_idx) or int(mat_idx) not in ctx.mat_idx_to_name:
                ctx.add_kept_unconvertible(
                    "expressions",
                    m_path,
                    mcb,
                    "material_index_has_no_name",
                    f"materialColorBind material={mat_idx!r} has no named material in glTF materials[].",
                )
                continue
            if not isinstance(btype, str) or btype not in mat_color_v1_to_v0:
                ctx.add_kept_unconvertible(
                    "expressions",
                    m_path,
                    mcb,
                    "unmapped_material_color_bind_type",
                    f"materialColorBind type={btype!r} has no VRM 0.x property mapping.",
                )
                continue
            if not (isinstance(tval, list) and len(tval) == 4 and all(_is_number(x) for x in tval)):
                ctx.add_kept_unconvertible(
                    "expressions",
                    m_path,
                    mcb,
                    "invalid_color_target_value",
                    "materialColorBind targetValue must be a 4-number RGBA list.",
                )
                continue
            v0_mat_vals.append(
                {
                    "materialName": ctx.mat_idx_to_name[int(mat_idx)],
                    "propertyName": mat_color_v1_to_v0[btype],
                    "targetValue": [_round_float(float(x)) for x in tval],
                }
            )
    elif raw_mcbs is not None:
        ctx.add_kept_unconvertible(
            "expressions",
            f"{src_path}.materialColorBinds",
            raw_mcbs,
            "invalid_field_type",
            "materialColorBinds must be a list.",
        )

    raw_ttbs = expr.get("textureTransformBinds", [])
    if isinstance(raw_ttbs, list):
        for t_idx, ttb in enumerate(raw_ttbs):
            t_path = f"{src_path}.textureTransformBinds[{t_idx}]"
            if not isinstance(ttb, Mapping):
                ctx.add_kept_unconvertible(
                    "expressions",
                    t_path,
                    ttb,
                    "invalid_texture_transform_bind",
                    "textureTransformBind entry must be a JSON object.",
                )
                continue
            mat_idx = ttb.get("material")
            scale = ttb.get("scale", [1.0, 1.0])
            offset = ttb.get("offset", [0.0, 0.0])
            if not _is_int(mat_idx) or int(mat_idx) not in ctx.mat_idx_to_name:
                ctx.add_kept_unconvertible(
                    "expressions",
                    t_path,
                    ttb,
                    "material_index_has_no_name",
                    f"textureTransformBind material={mat_idx!r} has no named material in glTF materials[].",
                )
                continue
            if not (
                isinstance(scale, list)
                and len(scale) == 2
                and all(_is_number(x) for x in scale)
                and isinstance(offset, list)
                and len(offset) == 2
                and all(_is_number(x) for x in offset)
            ):
                ctx.add_kept_unconvertible(
                    "expressions",
                    t_path,
                    ttb,
                    "invalid_texture_transform_value",
                    "textureTransformBind scale and offset must be 2-number lists.",
                )
                continue
            sx, sy = float(scale[0]), float(scale[1])
            ox, oy_gltf = float(offset[0]), float(offset[1])
            oy_unity = _round_float(1.0 - sy - oy_gltf)
            ctx.mark_rule("expression_texture_transform_uv")
            v0_mat_vals.append(
                {
                    "materialName": ctx.mat_idx_to_name[int(mat_idx)],
                    "propertyName": tex_st_prop,
                    "targetValue": [_round_float(sx), _round_float(sy), _round_float(ox), oy_unity],
                }
            )
    elif raw_ttbs is not None:
        ctx.add_kept_unconvertible(
            "expressions",
            f"{src_path}.textureTransformBinds",
            raw_ttbs,
            "invalid_field_type",
            "textureTransformBinds must be a list.",
        )

    active_overrides: dict[str, Any] = {}
    known_expr_keys = {
        "isBinary",
        "morphTargetBinds",
        "materialColorBinds",
        "textureTransformBinds",
    } | override_fields
    for ek, ev in expr.items():
        if ek in override_fields:
            if ev != default_override:
                active_overrides[ek] = ev
        elif ek not in known_expr_keys:
            ctx.add_kept_unconvertible(
                "expressions",
                f"{src_path}.{ek}",
                ev,
                "unmapped_expression_field",
                f"Unknown VRM 1.0 expression field '{ek}' is not in the mapping table.",
            )

    if active_overrides:
        ctx.add_information_loss(
            "expressions",
            f"{src_path}.overrides",
            "VRM.blendShapeMaster.blendShapeGroups",
            "vrm0_no_expression_override",
            "VRM 0.x BlendShapeGroup does not support overrideBlink/overrideLookAt/overrideMouth.",
            active_overrides,
            None,
        )

    return {
        "name": group_name,
        "presetName": v0_preset,
        "binds": v0_binds,
        "materialValues": v0_mat_vals,
        "isBinary": bool(expr.get("isBinary", False)),
    }


def _convert_expressions_v1_to_v0(
    v1_exprs: Mapping[str, Any], ctx: _ConversionContext
) -> dict[str, Any]:
    ctx.mark_section("expressions")
    cfg = ctx.mapping["expressions"]
    preset_v1_to_v0 = {v: k for k, v in cfg["preset_v0_to_v1"].items()}
    display_names: dict[str, str] = cfg["v0_preset_display_names"]
    custom_preset: str = str(cfg["v0_custom_preset_name"])
    non_eq: Mapping[str, Mapping[str, Any]] = cfg["non_equivalent_presets"]["v1_without_v0"]

    for key, val in v1_exprs.items():
        if key not in ("preset", "custom"):
            ctx.add_kept_unconvertible(
                "expressions",
                f"VRMC_vrm.expressions.{key}",
                val,
                "unmapped_expressions_section_field",
                f"VRM 1.0 expressions field '{key}' is not in the mapping table.",
            )

    groups: list[dict[str, Any]] = []

    raw_preset = v1_exprs.get("preset")
    if isinstance(raw_preset, Mapping):
        for p_key, expr in raw_preset.items():
            src_path = f"VRMC_vrm.expressions.preset.{p_key}"
            if p_key in preset_v1_to_v0:
                v0_preset = preset_v1_to_v0[p_key]
                g_name = display_names.get(v0_preset, v0_preset)
                group = _convert_single_expression_v1_to_v0(
                    src_path, expr, v0_preset, g_name, ctx
                )
                if group is not None:
                    out_idx = len(groups)
                    groups.append(group)
                    ctx.add_converted(
                        "expressions",
                        src_path,
                        f"VRM.blendShapeMaster.blendShapeGroups[{out_idx}]",
                        "expression_preset_mapping",
                        f"Mapped 1.0 preset '{p_key}' -> 0.x preset '{v0_preset}'.",
                    )
            elif p_key in non_eq:
                info = non_eq[p_key]
                g_name = str(info.get("custom_name") or p_key)
                group = _convert_single_expression_v1_to_v0(
                    src_path, expr, custom_preset, g_name, ctx
                )
                if group is not None:
                    out_idx = len(groups)
                    groups.append(group)
                    ctx.add_information_loss(
                        "expressions",
                        src_path,
                        f"VRM.blendShapeMaster.blendShapeGroups[{out_idx}]",
                        str(info.get("reason", "preset_downgraded_to_custom")),
                        str(info.get("detail", f"Downgraded '{p_key}' to custom BlendShapeGroup.")),
                        {"preset": p_key},
                        {"presetName": custom_preset, "name": g_name},
                    )
            else:
                ctx.add_kept_unconvertible(
                    "expressions",
                    src_path,
                    expr,
                    "unmapped_expression_preset",
                    f"VRM 1.0 expression preset '{p_key}' is not in the mapping table.",
                )
    elif raw_preset is not None:
        ctx.add_kept_unconvertible(
            "expressions",
            "VRMC_vrm.expressions.preset",
            raw_preset,
            "invalid_field_type",
            "VRMC_vrm.expressions.preset must be an object.",
        )

    raw_custom = v1_exprs.get("custom")
    if isinstance(raw_custom, Mapping):
        for c_name, expr in raw_custom.items():
            src_path = f"VRMC_vrm.expressions.custom.{c_name}"
            group = _convert_single_expression_v1_to_v0(
                src_path, expr, custom_preset, str(c_name), ctx
            )
            if group is not None:
                out_idx = len(groups)
                groups.append(group)
                ctx.add_converted(
                    "expressions",
                    src_path,
                    f"VRM.blendShapeMaster.blendShapeGroups[{out_idx}]",
                    "expression_custom_mapping",
                    f"Mapped 1.0 custom '{c_name}' -> 0.x custom BlendShapeGroup.",
                )
    elif raw_custom is not None:
        ctx.add_kept_unconvertible(
            "expressions",
            "VRMC_vrm.expressions.custom",
            raw_custom,
            "invalid_field_type",
            "VRMC_vrm.expressions.custom must be an object.",
        )

    return {"blendShapeGroups": groups}


def _convert_springbone_v1_to_v0(
    v1_sb: Mapping[str, Any], ctx: _ConversionContext
) -> dict[str, Any]:
    ctx.mark_section("springBone")
    sb_cfg = ctx.mapping["springBone"]
    unset_center = sb_cfg.get("v0_unset_center_value", -1)
    agg_mode = sb_cfg["v1_to_v0_joint_aggregation"]
    capsule_strategy = sb_cfg["v1_to_v0_capsule_strategy"]
    defaults = sb_cfg["default_joint_params"]
    axis_scale = ctx.vector_axis_scale("spring_bone_vector_axis")
    p_scales = ctx.mapping["coordinate_and_unit_rules"]["spring_bone_parameter_scale"]

    for key, val in v1_sb.items():
        if key not in ("specVersion", "colliders", "colliderGroups", "springs"):
            ctx.add_kept_unconvertible(
                "springBone",
                f"VRMC_springBone.{key}",
                val,
                "unmapped_springbone_section",
                f"VRM 1.0 VRMC_springBone field '{key}' is not in the mapping table.",
            )

    raw_colliders = v1_sb.get("colliders", [])
    if not isinstance(raw_colliders, list):
        ctx.add_kept_unconvertible(
            "springBone",
            "VRMC_springBone.colliders",
            raw_colliders,
            "invalid_field_type",
            "VRMC_springBone.colliders must be a list.",
        )
        raw_colliders = []

    raw_cgs = v1_sb.get("colliderGroups", [])
    if not isinstance(raw_cgs, list):
        ctx.add_kept_unconvertible(
            "springBone",
            "VRMC_springBone.colliderGroups",
            raw_cgs,
            "invalid_field_type",
            "VRMC_springBone.colliderGroups must be a list.",
        )
        raw_cgs = []

    referenced_collider_indices: set[int] = set()
    v0_collider_groups: list[dict[str, Any]] = []
    v1_cg_to_v0_cgs: dict[int, list[int]] = {}

    for cg_idx, cg in enumerate(raw_cgs):
        cg_path = f"VRMC_springBone.colliderGroups[{cg_idx}]"
        if not isinstance(cg, Mapping):
            ctx.add_kept_unconvertible(
                "springBone",
                cg_path,
                cg,
                "invalid_collider_group",
                "colliderGroup entry must be a JSON object.",
            )
            continue

        for cgk, cgv in cg.items():
            if cgk not in ("name", "colliders"):
                ctx.add_kept_unconvertible(
                    "springBone",
                    f"{cg_path}.{cgk}",
                    cgv,
                    "unmapped_collider_group_field",
                    f"Unknown VRMC_springBone colliderGroup field '{cgk}' is not in the mapping table.",
                )

        col_refs = cg.get("colliders", [])
        if not isinstance(col_refs, list):
            ctx.add_kept_unconvertible(
                "springBone",
                f"{cg_path}.colliders",
                col_refs,
                "invalid_field_type",
                "colliderGroup.colliders must be a list.",
            )
            continue

        by_node: dict[int, list[dict[str, Any]]] = {}
        node_order: list[int] = []
        for ref_pos, c_idx in enumerate(col_refs):
            if not _is_int(c_idx) or not (0 <= int(c_idx) < len(raw_colliders)):
                ctx.add_kept_unconvertible(
                    "springBone",
                    f"{cg_path}.colliders[{ref_pos}]",
                    c_idx,
                    "collider_index_out_of_range",
                    f"colliderGroup references invalid collider index {c_idx!r}.",
                )
                continue
            ci = int(c_idx)
            referenced_collider_indices.add(ci)
            col = raw_colliders[ci]
            c_path = f"VRMC_springBone.colliders[{ci}]"
            if not isinstance(col, Mapping):
                ctx.add_kept_unconvertible(
                    "springBone",
                    c_path,
                    col,
                    "invalid_collider_entry",
                    "Collider entry must be a JSON object.",
                )
                continue
            node_idx = col.get("node")
            shape = col.get("shape")
            if not _is_int(node_idx) or int(node_idx) < 0 or not isinstance(shape, Mapping):
                ctx.add_kept_unconvertible(
                    "springBone",
                    c_path,
                    col,
                    "invalid_collider_definition",
                    "Collider must have non-negative integer 'node' and object 'shape'.",
                )
                continue

            for ck, cv in col.items():
                if ck not in ("node", "shape"):
                    ctx.add_kept_unconvertible(
                        "springBone",
                        f"{c_path}.{ck}",
                        cv,
                        "unmapped_collider_field",
                        f"Unknown VRMC_springBone collider field '{ck}' is not in the mapping table.",
                    )

            ni = int(node_idx)
            if ni not in by_node:
                by_node[ni] = []
                node_order.append(ni)

            if "sphere" in shape and isinstance(shape["sphere"], Mapping):
                sp = shape["sphere"]
                offset_v0 = _v1_vec3_to_v0(sp.get("offset", [0.0, 0.0, 0.0]), axis_scale)
                rad = sp.get("radius", 0.0)
                if offset_v0 is not None and _is_number(rad):
                    by_node[ni].append(
                        {"offset": offset_v0, "radius": _round_float(float(rad))}
                    )
                    ctx.mark_rule("spring_bone_vector_axis")
                else:
                    ctx.add_kept_unconvertible(
                        "springBone",
                        f"{c_path}.shape.sphere",
                        sp,
                        "invalid_sphere_geometry",
                        "Sphere shape requires 3-number offset and numeric radius.",
                    )

            if "capsule" in shape and isinstance(shape["capsule"], Mapping):
                cap = shape["capsule"]
                off_v0 = _v1_vec3_to_v0(cap.get("offset", [0.0, 0.0, 0.0]), axis_scale)
                tail_v0 = _v1_vec3_to_v0(cap.get("tail", [0.0, 0.0, 0.0]), axis_scale)
                rad = cap.get("radius", 0.0)
                if off_v0 is not None and tail_v0 is not None and _is_number(rad):
                    r_val = _round_float(float(rad))
                    if capsule_strategy == "midpoint_sphere":
                        mid = {
                            k: _round_float((off_v0[k] + tail_v0[k]) * 0.5)
                            for k in ("x", "y", "z")
                        }
                        approx = [{"offset": mid, "radius": r_val}]
                    else:
                        approx = [
                            {"offset": off_v0, "radius": r_val},
                            {"offset": tail_v0, "radius": r_val},
                        ]
                    by_node[ni].extend(approx)
                    ctx.mark_rule("spring_bone_vector_axis", len(approx))
                    ctx.add_information_loss(
                        "springBone",
                        f"{c_path}.shape.capsule",
                        "VRM.secondaryAnimation.colliderGroups",
                        "capsule_approximated_as_spheres",
                        f"VRM 0.x supports sphere colliders only; approximated capsule via '{capsule_strategy}'.",
                        col,
                        approx,
                    )
                else:
                    ctx.add_kept_unconvertible(
                        "springBone",
                        f"{c_path}.shape.capsule",
                        cap,
                        "invalid_capsule_geometry",
                        "Capsule shape requires 3-number offset, 3-number tail, and numeric radius.",
                    )

            for sk, sv in shape.items():
                if sk not in ("sphere", "capsule"):
                    ctx.add_kept_unconvertible(
                        "springBone",
                        f"{c_path}.shape.{sk}",
                        sv,
                        "unmapped_collider_shape",
                        f"Collider shape '{sk}' is not supported by VRM 0.x or in mapping table.",
                    )

        created_v0_indices: list[int] = []
        for ni in node_order:
            if not by_node[ni]:
                continue
            v0_idx = len(v0_collider_groups)
            v0_collider_groups.append({"node": ni, "colliders": by_node[ni]})
            created_v0_indices.append(v0_idx)

        v1_cg_to_v0_cgs[cg_idx] = created_v0_indices
        if len(created_v0_indices) > 1:
            ctx.add_information_loss(
                "springBone",
                cg_path,
                f"VRM.secondaryAnimation.colliderGroups{created_v0_indices}",
                "collider_group_split_by_node",
                f"VRM 1.0 colliderGroup spanned {len(created_v0_indices)} distinct nodes; split into per-node VRM 0.x colliderGroups.",
                cg,
                created_v0_indices,
            )
        elif len(created_v0_indices) == 1:
            ctx.add_converted(
                "springBone",
                cg_path,
                f"VRM.secondaryAnimation.colliderGroups[{created_v0_indices[0]}]",
                "spring_bone_collider_group",
            )

    for ci, col in enumerate(raw_colliders):
        if ci not in referenced_collider_indices:
            ctx.add_kept_unconvertible(
                "springBone",
                f"VRMC_springBone.colliders[{ci}]",
                col,
                "unreferenced_vrm1_collider",
                "VRM 1.0 collider is not referenced by any colliderGroup; VRM 0.x requires colliders inside colliderGroups.",
            )

    v0_bone_groups: list[dict[str, Any]] = []
    raw_springs = v1_sb.get("springs", [])
    if isinstance(raw_springs, list):
        for sp_idx, sp in enumerate(raw_springs):
            sp_path = f"VRMC_springBone.springs[{sp_idx}]"
            if not isinstance(sp, Mapping):
                ctx.add_kept_unconvertible(
                    "springBone",
                    sp_path,
                    sp,
                    "invalid_spring_entry",
                    "Spring entry must be a JSON object.",
                )
                continue

            for sk, sv in sp.items():
                if sk not in ("name", "joints", "colliderGroups", "center"):
                    ctx.add_kept_unconvertible(
                        "springBone",
                        f"{sp_path}.{sk}",
                        sv,
                        "unmapped_springbone_field",
                        f"Unknown VRMC_springBone spring field '{sk}' is not in the mapping table.",
                    )

            raw_joints = sp.get("joints", [])
            if not isinstance(raw_joints, list) or len(raw_joints) == 0:
                ctx.add_kept_unconvertible(
                    "springBone",
                    sp_path,
                    sp,
                    "empty_spring_joints",
                    "VRM 1.0 spring has no joints to convert into VRM 0.x boneGroup.",
                )
                continue

            joint_nodes: list[int] = []
            joint_params: list[dict[str, Any]] = []
            invalid_joints = False
            for j_idx, j in enumerate(raw_joints):
                j_path = f"{sp_path}.joints[{j_idx}]"
                if not isinstance(j, Mapping) or not _is_int(j.get("node")) or int(j["node"]) < 0:
                    ctx.add_kept_unconvertible(
                        "springBone",
                        j_path,
                        j,
                        "invalid_joint_entry",
                        "Spring joint must be an object with non-negative integer 'node'.",
                    )
                    invalid_joints = True
                    continue
                for jk, jv in j.items():
                    if jk not in ("node", "hitRadius", "stiffness", "gravityPower", "gravityDir", "dragForce"):
                        ctx.add_kept_unconvertible(
                            "springBone",
                            f"{j_path}.{jk}",
                            jv,
                            "unmapped_spring_joint_field",
                            f"Unknown VRMC_springBone joint field '{jk}' is not in the mapping table.",
                        )
                joint_nodes.append(int(j["node"]))
                gd = j.get("gravityDir", defaults["gravityDir"])
                if not (isinstance(gd, list) and len(gd) == 3 and all(_is_number(x) for x in gd)):
                    gd = list(defaults["gravityDir"])
                joint_params.append(
                    {
                        "stiffness": float(j.get("stiffness", defaults["stiffness"])),
                        "dragForce": float(j.get("dragForce", defaults["dragForce"])),
                        "gravityPower": float(j.get("gravityPower", defaults["gravityPower"])),
                        "hitRadius": float(j.get("hitRadius", defaults["hitRadius"])),
                        "gravityDir": [float(x) for x in gd],
                    }
                )

            if not joint_nodes:
                if not invalid_joints:
                    ctx.add_kept_unconvertible(
                        "springBone",
                        sp_path,
                        sp,
                        "empty_spring_joints",
                        "Spring has no valid joint nodes.",
                    )
                continue

            first_p = joint_params[0]
            params_vary = any(
                abs(p["stiffness"] - first_p["stiffness"]) > _FLOAT_EPS
                or abs(p["dragForce"] - first_p["dragForce"]) > _FLOAT_EPS
                or abs(p["gravityPower"] - first_p["gravityPower"]) > _FLOAT_EPS
                or abs(p["hitRadius"] - first_p["hitRadius"]) > _FLOAT_EPS
                or not _vec3_close(p["gravityDir"], first_p["gravityDir"])
                for p in joint_params[1:]
            )

            if agg_mode == "mean" and params_vary:
                n_j = len(joint_params)
                chosen = {
                    "stiffness": sum(p["stiffness"] for p in joint_params) / n_j,
                    "dragForce": sum(p["dragForce"] for p in joint_params) / n_j,
                    "gravityPower": sum(p["gravityPower"] for p in joint_params) / n_j,
                    "hitRadius": sum(p["hitRadius"] for p in joint_params) / n_j,
                    "gravityDir": [
                        sum(p["gravityDir"][i] for p in joint_params) / n_j
                        for i in range(3)
                    ],
                }
            else:
                chosen = first_p

            stiff_v0 = _round_float(chosen["stiffness"] * float(p_scales["stiffness_v1_to_v0_scale"]))
            drag_v0 = _round_float(chosen["dragForce"] * float(p_scales["drag_force_v1_to_v0_scale"]))
            gpow_v0 = _round_float(chosen["gravityPower"] * float(p_scales["gravity_power_v1_to_v0_scale"]))
            hrad_v0 = _round_float(chosen["hitRadius"] * float(p_scales["hit_radius_v1_to_v0_scale"]))
            gdir_v0 = _v1_vec3_to_v0(chosen["gravityDir"], axis_scale)
            assert gdir_v0 is not None
            ctx.mark_rule("spring_bone_vector_axis")
            ctx.mark_rule("spring_bone_parameter_scale")

            remapped_cgs: list[int] = []
            raw_sp_cgs = sp.get("colliderGroups", [])
            if isinstance(raw_sp_cgs, list):
                for ref_i, cg_ref in enumerate(raw_sp_cgs):
                    if _is_int(cg_ref) and int(cg_ref) in v1_cg_to_v0_cgs:
                        for v0_ci in v1_cg_to_v0_cgs[int(cg_ref)]:
                            if v0_ci not in remapped_cgs:
                                remapped_cgs.append(v0_ci)
                    else:
                        ctx.add_kept_unconvertible(
                            "springBone",
                            f"{sp_path}.colliderGroups[{ref_i}]",
                            cg_ref,
                            "collider_group_index_out_of_range",
                            f"Spring references unknown colliderGroup index {cg_ref!r}.",
                        )

            center_raw = sp.get("center")
            center_v0 = int(center_raw) if _is_int(center_raw) and int(center_raw) >= 0 else unset_center

            bg_idx = len(v0_bone_groups)
            bg_obj: dict[str, Any] = {
                "comment": str(sp.get("name", "")),
                "stiffiness": stiff_v0,
                "gravityPower": gpow_v0,
                "gravityDir": gdir_v0,
                "dragForce": drag_v0,
                "center": center_v0,
                "hitRadius": hrad_v0,
                "bones": [joint_nodes[0]],
                "colliderGroups": remapped_cgs,
            }
            v0_bone_groups.append(bg_obj)

            if params_vary:
                ctx.add_information_loss(
                    "springBone",
                    f"{sp_path}.joints",
                    f"VRM.secondaryAnimation.boneGroups[{bg_idx}]",
                    "per_joint_parameters_collapsed_to_bonegroup",
                    f"VRM 0.x boneGroup only supports uniform chain parameters; collapsed {len(joint_params)} varying joints via '{agg_mode}'.",
                    raw_joints,
                    bg_obj,
                )

            if ctx.nodes:
                expected_subtree = _collect_subtree_preorder(ctx.nodes, joint_nodes[0])
                if expected_subtree != joint_nodes:
                    ctx.add_information_loss(
                        "springBone",
                        f"{sp_path}.joints",
                        f"VRM.secondaryAnimation.boneGroups[{bg_idx}].bones",
                        "explicit_joint_list_differs_from_subtree",
                        f"VRM 1.0 explicit joint list {joint_nodes} differs from full child subtree {expected_subtree} under root node {joint_nodes[0]}.",
                        joint_nodes,
                        [joint_nodes[0]],
                    )

            ctx.add_converted(
                "springBone",
                sp_path,
                f"VRM.secondaryAnimation.boneGroups[{bg_idx}]",
                "spring_bone_spring_to_group",
                f"Converted {len(joint_nodes)} joint(s) rooted at node {joint_nodes[0]}.",
            )
    elif raw_springs is not None:
        ctx.add_kept_unconvertible(
            "springBone",
            "VRMC_springBone.springs",
            raw_springs,
            "invalid_field_type",
            "VRMC_springBone.springs must be a list.",
        )

    return {
        "boneGroups": v0_bone_groups,
        "colliderGroups": v0_collider_groups,
    }


# ---------------------------------------------------------------------------
# Top-level conversion orchestration
# ---------------------------------------------------------------------------


def _update_extension_lists(
    result: dict[str, Any],
    remove_names: Sequence[str],
    add_names: Sequence[str],
) -> None:
    remove_set = set(remove_names)

    used = result.get("extensionsUsed")
    new_used = [e for e in used if e not in remove_set] if isinstance(used, list) else []
    for name in add_names:
        if name not in new_used:
            new_used.append(name)
    result["extensionsUsed"] = new_used

    if "extensionsRequired" in result and isinstance(result["extensionsRequired"], list):
        had_removed = any(e in remove_set for e in result["extensionsRequired"])
        new_req = [e for e in result["extensionsRequired"] if e not in remove_set]
        if had_removed and add_names:
            if add_names[0] not in new_req:
                new_req.append(add_names[0])
        result["extensionsRequired"] = new_req


def _attach_preserved_extras(result: dict[str, Any], ctx: _ConversionContext) -> None:
    if not ctx.preserved_in_extras:
        return
    extras = result.get("extras")
    if extras is None:
        extras = {}
        result["extras"] = extras
    elif not isinstance(extras, dict):
        result["extras"] = {"_original_extras": extras}
        extras = result["extras"]
    extras["vrm_convert_preserved"] = {
        "source_version": ctx.source_version,
        "target_version": ctx.target_version,
        "items": copy.deepcopy(ctx.preserved_in_extras),
    }


def _convert_materials_v0_to_v1(
    entries: Any, result: dict[str, Any], ctx: _ConversionContext
) -> list[str]:
    """Move VRM/MToon settings to the materials; return the extensions used.

    Entries that were not moved keep the record they always had: the whole list
    when nothing was moved, otherwise one record per entry.
    """
    root = ctx.mapping["extensions"]["vrm0"]["root"]
    info = ctx.mapping["extensions"]["vrm0"]["out_of_scope_sections"].get("materialProperties", {})
    reason = str(info.get("reason", "out_of_scope"))
    detail = str(info.get("detail", "Section 'materialProperties' is out of scope."))
    section_path = f"{root}.materialProperties"

    outcome = convert_mtoon_v0.migrate_mtoon_materials(result, entries)
    if not outcome.migrated:
        ctx.add_kept_unconvertible("root", section_path, entries, reason, detail)
        return []

    ctx.mark_section("materials")
    for item in outcome.migrated:
        path = f"{section_path}[{item.index}]"
        target = f"materials[{item.index}].extensions.VRMC_materials_mtoon"
        note = f"Moved the MToon settings of '{entries[item.index].get('name', '')}'."
        if item.shade_texture_filled:
            note += " The shade texture was empty, so the main texture is used for it."
        ctx.add_converted("materials", path, target, "mtoon0_to_mtoon1", note)
        for sub, why, text, original, new in item.losses:
            ctx.add_information_loss("materials", f"{path}.{sub}", target, why, text, original, new)
        for sub, why, text, original in item.unknown:
            ctx.add_kept_unconvertible("materials", f"{path}.{sub}", original, why, text)
    moved = {item.index for item in outcome.migrated}
    for index, entry in enumerate(entries):
        if index not in moved:
            ctx.add_kept_unconvertible("root", f"{section_path}[{index}]", entry, reason, detail)
    return outcome.extensions_used


def _run_v0_to_v1(result: dict[str, Any], ctx: _ConversionContext) -> None:
    v0_ext_cfg = ctx.mapping["extensions"]["vrm0"]
    v1_ext_cfg = ctx.mapping["extensions"]["vrm1"]
    v0_root = v0_ext_cfg["root"]
    v1_root = v1_ext_cfg["root"]
    v1_sb_name = v1_ext_cfg["spring_bone"]
    out_of_scope = v0_ext_cfg["out_of_scope_sections"]
    unconv_top = v0_ext_cfg["unconvertible_top_level_fields"]

    v0_data = result["extensions"].pop(v0_root)
    v1_vrm: dict[str, Any] = {"specVersion": v1_ext_cfg["default_spec_version"]}
    v1_sb: dict[str, Any] | None = None

    ctx.mark_rule("gltf_forward_axis_convention")

    head_node: int | None = None
    if "humanoid" in v0_data:
        raw_hum = v0_data["humanoid"]
        if isinstance(raw_hum, Mapping):
            v1_vrm["humanoid"] = _convert_humanoid_v0_to_v1(raw_hum, ctx)
            head_spec = v1_vrm["humanoid"].get("humanBones", {}).get("head")
            if isinstance(head_spec, Mapping) and _is_int(head_spec.get("node")):
                head_node = int(head_spec["node"])
        else:
            ctx.add_kept_unconvertible(
                "humanoid",
                f"{v0_root}.humanoid",
                raw_hum,
                "invalid_section_type",
                f"extensions.{v0_root}.humanoid must be a JSON object.",
            )

    if "meta" in v0_data:
        raw_meta = v0_data["meta"]
        if isinstance(raw_meta, Mapping):
            v1_vrm["meta"] = _convert_meta_v0_to_v1(raw_meta, ctx)
        else:
            ctx.add_kept_unconvertible(
                "meta",
                f"{v0_root}.meta",
                raw_meta,
                "invalid_section_type",
                f"extensions.{v0_root}.meta must be a JSON object.",
            )

    if "firstPerson" in v0_data:
        raw_fp = v0_data["firstPerson"]
        if isinstance(raw_fp, Mapping):
            v1_fp, v1_look_at = _convert_first_person_v0_to_v1(raw_fp, head_node, ctx)
            if v1_fp:
                v1_vrm["firstPerson"] = v1_fp
            if v1_look_at:
                v1_vrm["lookAt"] = v1_look_at
        else:
            ctx.add_kept_unconvertible(
                "firstPerson",
                f"{v0_root}.firstPerson",
                raw_fp,
                "invalid_section_type",
                f"extensions.{v0_root}.firstPerson must be a JSON object.",
            )

    if "blendShapeMaster" in v0_data:
        raw_bsm = v0_data["blendShapeMaster"]
        if isinstance(raw_bsm, Mapping):
            v1_expr = _convert_expressions_v0_to_v1(raw_bsm, ctx)
            if v1_expr:
                v1_vrm["expressions"] = v1_expr
        else:
            ctx.add_kept_unconvertible(
                "expressions",
                f"{v0_root}.blendShapeMaster",
                raw_bsm,
                "invalid_section_type",
                f"extensions.{v0_root}.blendShapeMaster must be a JSON object.",
            )

    if "secondaryAnimation" in v0_data:
        raw_sec = v0_data["secondaryAnimation"]
        if isinstance(raw_sec, Mapping):
            v1_sb = _convert_springbone_v0_to_v1(raw_sec, ctx)
        else:
            ctx.add_kept_unconvertible(
                "springBone",
                f"{v0_root}.secondaryAnimation",
                raw_sec,
                "invalid_section_type",
                f"extensions.{v0_root}.secondaryAnimation must be a JSON object.",
            )

    handled_top = {
        "specVersion",
        "meta",
        "humanoid",
        "firstPerson",
        "blendShapeMaster",
        "secondaryAnimation",
        "materialProperties",
    }
    material_exts: list[str] = []
    if "materialProperties" in v0_data:
        material_exts = _convert_materials_v0_to_v1(v0_data["materialProperties"], result, ctx)

    for key, val in v0_data.items():
        if key in handled_top:
            continue
        src_path = f"{v0_root}.{key}"
        if key in out_of_scope:
            info = out_of_scope[key]
            ctx.add_kept_unconvertible(
                "root",
                src_path,
                val,
                str(info.get("reason", "out_of_scope")),
                str(info.get("detail", f"Section '{key}' is out of scope.")),
            )
        elif key in unconv_top:
            info = unconv_top[key]
            ctx.add_kept_unconvertible(
                "root",
                src_path,
                val,
                str(info.get("reason", "no_vrm1_equivalent_field")),
                str(info.get("detail", f"Field '{key}' has no VRM 1.0 equivalent.")),
            )
        else:
            ctx.add_kept_unconvertible(
                "root",
                src_path,
                val,
                "unmapped_vrm0_section",
                f"Top-level VRM 0.x key '{key}' is not in the mapping table.",
            )

    result["extensions"][v1_root] = v1_vrm
    added_exts = [v1_root]
    if v1_sb is not None:
        result["extensions"][v1_sb_name] = v1_sb
        added_exts.append(v1_sb_name)
    added_exts.extend(material_exts)

    _update_extension_lists(result, [v0_root], added_exts)
    _attach_preserved_extras(result, ctx)


def _run_v1_to_v0(result: dict[str, Any], ctx: _ConversionContext) -> None:
    v0_ext_cfg = ctx.mapping["extensions"]["vrm0"]
    v1_ext_cfg = ctx.mapping["extensions"]["vrm1"]
    v0_root = v0_ext_cfg["root"]
    v1_root = v1_ext_cfg["root"]
    v1_sb_name = v1_ext_cfg["spring_bone"]
    out_of_scope_siblings = v1_ext_cfg["out_of_scope_sibling_extensions"]

    v1_data = result["extensions"].pop(v1_root)
    v1_sb_data = result["extensions"].pop(v1_sb_name, None)

    v0_vrm: dict[str, Any] = {"specVersion": v0_ext_cfg["default_spec_version"]}
    ctx.mark_rule("gltf_forward_axis_convention")

    head_node: int | None = None
    if "humanoid" in v1_data:
        raw_hum = v1_data["humanoid"]
        if isinstance(raw_hum, Mapping):
            v0_vrm["humanoid"] = _convert_humanoid_v1_to_v0(raw_hum, ctx)
            for b in v0_vrm["humanoid"].get("humanBones", []):
                if b.get("bone") == "head" and _is_int(b.get("node")):
                    head_node = int(b["node"])
                    break
        else:
            ctx.add_kept_unconvertible(
                "humanoid",
                f"{v1_root}.humanoid",
                raw_hum,
                "invalid_section_type",
                f"extensions.{v1_root}.humanoid must be a JSON object.",
            )

    if "meta" in v1_data:
        raw_meta = v1_data["meta"]
        if isinstance(raw_meta, Mapping):
            v0_vrm["meta"] = _convert_meta_v1_to_v0(raw_meta, ctx)
        else:
            ctx.add_kept_unconvertible(
                "meta",
                f"{v1_root}.meta",
                raw_meta,
                "invalid_section_type",
                f"extensions.{v1_root}.meta must be a JSON object.",
            )

    raw_fp = v1_data.get("firstPerson")
    raw_la = v1_data.get("lookAt")
    fp_valid = isinstance(raw_fp, Mapping)
    la_valid = isinstance(raw_la, Mapping)
    if "firstPerson" in v1_data and not fp_valid:
        ctx.add_kept_unconvertible(
            "firstPerson",
            f"{v1_root}.firstPerson",
            raw_fp,
            "invalid_section_type",
            f"extensions.{v1_root}.firstPerson must be a JSON object.",
        )
    if "lookAt" in v1_data and not la_valid:
        ctx.add_kept_unconvertible(
            "lookAt",
            f"{v1_root}.lookAt",
            raw_la,
            "invalid_section_type",
            f"extensions.{v1_root}.lookAt must be a JSON object.",
        )
    if fp_valid or la_valid:
        v0_vrm["firstPerson"] = _convert_first_person_and_look_at_v1_to_v0(
            raw_fp if fp_valid else None,
            raw_la if la_valid else None,
            head_node,
            ctx,
        )

    if "expressions" in v1_data:
        raw_expr = v1_data["expressions"]
        if isinstance(raw_expr, Mapping):
            v0_vrm["blendShapeMaster"] = _convert_expressions_v1_to_v0(raw_expr, ctx)
        else:
            ctx.add_kept_unconvertible(
                "expressions",
                f"{v1_root}.expressions",
                raw_expr,
                "invalid_section_type",
                f"extensions.{v1_root}.expressions must be a JSON object.",
            )

    if v1_sb_data is not None:
        if isinstance(v1_sb_data, Mapping):
            v0_vrm["secondaryAnimation"] = _convert_springbone_v1_to_v0(v1_sb_data, ctx)
        else:
            ctx.add_kept_unconvertible(
                "springBone",
                f"extensions.{v1_sb_name}",
                v1_sb_data,
                "invalid_section_type",
                f"extensions.{v1_sb_name} must be a JSON object.",
            )

    handled_top = {"specVersion", "meta", "humanoid", "firstPerson", "lookAt", "expressions"}
    for key, val in v1_data.items():
        if key in handled_top:
            continue
        ctx.add_kept_unconvertible(
            "root",
            f"{v1_root}.{key}",
            val,
            "unmapped_vrm1_section",
            f"Top-level VRM 1.0 key '{key}' is not in the mapping table.",
        )

    for ext_name, ext_val in result["extensions"].items():
        if ext_name in out_of_scope_siblings:
            info = out_of_scope_siblings[ext_name]
            ctx.add_kept_unconvertible(
                "extensions",
                f"extensions.{ext_name}",
                ext_val,
                str(info.get("reason", "out_of_scope_extension")),
                str(info.get("detail", f"Sibling extension '{ext_name}' kept intact.")),
                preserved_at=f"extensions.{ext_name}",
            )
        elif ext_name.startswith("VRMC_"):
            ctx.add_kept_unconvertible(
                "extensions",
                f"extensions.{ext_name}",
                ext_val,
                "unmapped_vrm1_extension",
                f"Unknown VRM 1.0 extension '{ext_name}' is not in the mapping table; kept intact in extensions.",
                preserved_at=f"extensions.{ext_name}",
            )

    result["extensions"][v0_root] = v0_vrm
    removed_exts = [v1_root]
    if v1_sb_data is not None:
        removed_exts.append(v1_sb_name)
    _update_extension_lists(result, removed_exts, [v0_root])
    _attach_preserved_extras(result, ctx)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def convert_version(
    gltf: Mapping[str, Any],
    target_version: str | None = None,
    *,
    mapping: Mapping[str, Any] | None = None,
    mapping_path: str | Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Convert a glTF JSON dict between VRM 0.x and VRM 1.0 non-destructively.

    The mesh data of a GLB is not part of its JSON. For a GLB, use
    :func:`convert_version_with_bin`; here the model then keeps its direction
    and ``report["orientation"]["status"]`` is ``"not_rotated"``.
    """
    result, _, report = convert_version_with_bin(
        gltf, None, target_version, mapping=mapping, mapping_path=mapping_path
    )
    return result, report


def convert_version_with_bin(
    gltf: Mapping[str, Any],
    bin_chunk: bytes | None,
    target_version: str | None = None,
    *,
    mapping: Mapping[str, Any] | None = None,
    mapping_path: str | Path | None = None,
) -> tuple[dict[str, Any], bytes | None, dict[str, Any]]:
    """Convert glTF JSON together with its GLB BIN chunk; inputs are not modified.

    Returns ``(gltf, bin_chunk, report)``. The returned bytes belong to the
    returned JSON and must replace the original BIN chunk.
    """
    if mapping is not None:
        active_mapping = validate_version_mapping(mapping)
        mapping_source = "<in-memory>"
    else:
        resolved_path = Path(mapping_path) if mapping_path is not None else DEFAULT_MAPPING_PATH
        active_mapping = load_version_mapping(resolved_path)
        mapping_source = str(resolved_path)

    source_version = detect_vrm_version(gltf, mapping=active_mapping)
    resolved_target = _normalize_target_version(target_version, source_version)

    result, out_bin, orientation = convert_orientation.rotate_y180(dict(gltf), bin_chunk)
    if orientation["status"] == convert_orientation.STATUS_NOT_ROTATED:
        result = copy.deepcopy(result)
    ctx = _ConversionContext(
        source_version=source_version,
        target_version=resolved_target,
        mapping=active_mapping,
        mapping_source=mapping_source,
        gltf_source=gltf,
    )
    ctx.orientation = orientation

    if source_version == "0.x" and resolved_target == "1.0":
        _run_v0_to_v1(result, ctx)
    elif source_version == "1.0" and resolved_target == "0.x":
        _run_v1_to_v0(result, ctx)
    else:
        raise VersionInputError(
            f"Unsupported conversion direction: {source_version} -> {resolved_target}."
        )

    return result, out_bin, ctx.build_report()


def convert_vrm0_to_vrm1(
    gltf: Mapping[str, Any],
    *,
    mapping: Mapping[str, Any] | None = None,
    mapping_path: str | Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Convenience wrapper to convert VRM 0.x glTF dict to VRM 1.0."""
    return convert_version(
        gltf, target_version="1.0", mapping=mapping, mapping_path=mapping_path
    )


def convert_vrm1_to_vrm0(
    gltf: Mapping[str, Any],
    *,
    mapping: Mapping[str, Any] | None = None,
    mapping_path: str | Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Convenience wrapper to convert VRM 1.0 glTF dict to VRM 0.x."""
    return convert_version(
        gltf, target_version="0.x", mapping=mapping, mapping_path=mapping_path
    )


def format_version_report_text(report: Mapping[str, Any]) -> str:
    """Render a human-readable text summary of a version conversion report."""
    s = report["summary"]
    lines: list[str] = [
        f"VRM Version Conversion Report ({report['source_version']} -> {report['target_version']})",
        f"Mapping: {report['mapping_file']} (schema v{report['mapping_schema_version']})",
        f"Sections converted: {', '.join(s['sections_converted']) or '(none)'}",
        (
            f"Counts: converted={s['converted_count']}, "
            f"kept_unconvertible={s['kept_unconvertible_count']}, "
            f"information_loss={s['information_loss_count']}"
        ),
        (
            f"Model orientation: {report['orientation']['status']} "
            f"({report['orientation']['detail']})"
        ),
        "",
        "[Coordinate & Unit Conversion Rules]",
    ]
    for rule in report.get("coordinate_and_unit_rules", []):
        lines.append(
            f"  - {rule['rule_id']} ({rule['domain']}, applied={rule['applied_count']}): {rule['description']}"
        )

    if report.get("kept_unconvertible"):
        lines.append("")
        lines.append("[Kept Unconvertible Items]")
        for item in report["kept_unconvertible"]:
            lines.append(
                f"  - [{item['section']}] {item['source_path']} ({item['reason']}): "
                f"{item['detail']} -> preserved at {item['preserved_at']}"
            )

    if report.get("information_loss"):
        lines.append("")
        lines.append("[Information Loss Items]")
        for item in report["information_loss"]:
            lines.append(
                f"  - [{item['section']}] {item['source_path']} -> {item['target_path']} "
                f"({item['reason']}): {item['detail']}"
            )

    return "\n".join(lines) + "\n"


def convert_version_file(
    input_path: str | Path,
    output_path: str | Path,
    *,
    target_version: str | None = None,
    report_path: str | Path | None = None,
    text_report_path: str | Path | None = None,
    mapping_path: str | Path | None = None,
    indent: int = 2,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Read a glTF JSON file, convert VRM version, and write outputs safely.

    Guarantees:
    - Never overwrites the input file or mapping file.
    - Performs all validation and conversion in memory before creating any
      output file; on any error, raises ``VersionConversionError`` and writes
      nothing.
    """
    in_p = Path(input_path)
    out_p = Path(output_path)
    map_p = Path(mapping_path) if mapping_path is not None else DEFAULT_MAPPING_PATH
    rep_p = Path(report_path) if report_path is not None else None
    txt_p = Path(text_report_path) if text_report_path is not None else None

    if _same_path(out_p, in_p) or _same_path(out_p, map_p):
        raise VersionInputError(
            f"Output path '{out_p}' must not overwrite input file '{in_p}' or mapping file '{map_p}'."
        )
    if rep_p is not None and (
        _same_path(rep_p, in_p) or _same_path(rep_p, map_p) or _same_path(rep_p, out_p)
    ):
        raise VersionInputError(
            f"Report path '{rep_p}' must be distinct from input, output, and mapping paths."
        )
    if txt_p is not None and (
        _same_path(txt_p, in_p)
        or _same_path(txt_p, map_p)
        or _same_path(txt_p, out_p)
        or (rep_p is not None and _same_path(txt_p, rep_p))
    ):
        raise VersionInputError(
            f"Text report path '{txt_p}' must be distinct from input, output, report, and mapping paths."
        )

    try:
        raw_text = in_p.read_text(encoding="utf-8")
    except OSError as exc:
        raise VersionInputError(f"Failed to read input file '{in_p}': {exc}") from exc

    try:
        gltf_data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise VersionInputError(f"Invalid JSON in input file '{in_p}': {exc}") from exc

    converted, report = convert_version(
        gltf_data,
        target_version=target_version,
        mapping_path=map_p,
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
        txt_p.write_text(format_version_report_text(report), encoding="utf-8")

    return converted, report


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="convert_version.py",
        description=(
            "Convert a glTF 2.0 JSON file between VRM 0.x (VRM) and VRM 1.0 "
            "(VRMC_vrm, VRMC_springBone) using an external JSON mapping table "
            "with a full conversion, preservation, and information-loss report."
        ),
    )
    parser.add_argument("input", help="Input glTF 2.0 JSON file path.")
    parser.add_argument(
        "--to",
        "--target",
        dest="target",
        default="auto",
        help="Target VRM version: '1.0', '0.x', or 'auto' (default: auto-toggle).",
    )
    parser.add_argument(
        "-o",
        "--output",
        default=None,
        help="Output glTF JSON path (default: <stem>.vrm1.json / <stem>.vrm0.json / <stem>.converted.json).",
    )
    parser.add_argument(
        "-r",
        "--report",
        default=None,
        help="Output report JSON path (default: <stem>.version_report.json).",
    )
    parser.add_argument(
        "--text-report",
        default=None,
        help="Optional path to write a human-readable text report.",
    )
    parser.add_argument(
        "--mapping",
        "--config",
        dest="mapping",
        default=None,
        help=f"External version mapping JSON path (default: {DEFAULT_MAPPING_PATH}).",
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
    target_arg = str(args.target).strip().lower()
    if args.output is not None:
        out_path = Path(args.output)
    elif target_arg in ("1", "1.0", "vrm1", "vrm1.0"):
        out_path = in_path.with_name(f"{in_path.stem}.vrm1.json")
    elif target_arg in ("0", "0.0", "0.x", "vrm0", "vrm0.x"):
        out_path = in_path.with_name(f"{in_path.stem}.vrm0.json")
    else:
        out_path = in_path.with_name(f"{in_path.stem}.converted.json")

    rep_path = (
        Path(args.report)
        if args.report is not None
        else in_path.with_name(f"{in_path.stem}.version_report.json")
    )

    try:
        _, report = convert_version_file(
            input_path=in_path,
            output_path=out_path,
            target_version=args.target,
            report_path=rep_path,
            text_report_path=args.text_report,
            mapping_path=args.mapping,
            indent=args.indent,
        )
    except (VersionConversionError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    s = report["summary"]
    print(
        f"VRM version conversion complete ({report['source_version']} -> {report['target_version']}): "
        f"converted={s['converted_count']}, "
        f"kept_unconvertible={s['kept_unconvertible_count']}, "
        f"information_loss={s['information_loss_count']}. "
        f"Output: {out_path} | Report: {rep_path}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
