"""Convert standard glTF 2.0 materials to VRM 1.0 MToon (VRMC_materials_mtoon).

Adjacent module to ``convert_rules.py`` and ``convert_apply.py`` (without
modifying their public APIs). Extends vrm-convert beyond dedicated shader rule
tables (such as lilToon -> MToon) so that standard glTF metallic-roughness
materials and bare glTF materials can be mechanically converted to VRM 1.0
``VRMC_materials_mtoon`` with documented, reproducible default derivations.

Design guarantees:
- Preserves source color information (``baseColorFactor`` / ``baseColorTexture``)
  as well as MToon-compatible glTF properties (``normalTexture``,
  ``emissiveFactor``, ``emissiveTexture``, ``alphaMode``, ``alphaCutoff``,
  ``doubleSided``, ``KHR_materials_emissive_strength``).
- Explicitly removes and reports properties that have no MToon counterpart
  (``metallicFactor``, ``roughnessFactor``, ``metallicRoughnessTexture``,
  ``occlusionTexture``, and PBR-only extensions such as
  ``KHR_materials_clearcoat``) in the diff report under ``dropped``.
- Every generated ``VRMC_materials_mtoon`` parameter has an explicit derivation
  rule recorded both in code (``DERIVATION_RULES``) and in the returned diff
  report (``rule_id``, ``basis``, ``rationale``).
- Already-MToon materials and out-of-scope materials (``KHR_materials_unlit``,
  ``KHR_materials_pbrSpecularGlossiness``, and custom third-party shaders such
  as lilToon/UTS/Poiyomi) are left completely unchanged and reported with
  explicit reasons.
- Never mutates the input glTF dictionary and never overwrites input files.
- Uses the Python standard library only and performs no network access.
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

REPORT_SCHEMA_VERSION = 1
MTOON_EXTENSION_NAME = "VRMC_materials_mtoon"
MTOON_SPEC_VERSION = "1.0"

# ---------------------------------------------------------------------------
# Principled MToon default derivation constants
# ---------------------------------------------------------------------------
# All glTF / VRM 1.0 MToon color factors live in linear RGB [0.0, 1.0].
#
# 1. shadeColorFactor:
#    Multiplying linear RGB by 0.70 corresponds to 0.70**(1/2.2) ~= 0.850 in
#    perceptual sRGB lightness (IEC 61966-2-1: sRGB 0.85 -> linear ~0.692),
#    giving a ~15% perceptual shadow darkening while strictly preserving hue
#    and chromaticity across arbitrary material colors (skin, hair, cloth,
#    props). When baseColorTexture is present, shadeMultiplyTexture mirrors
#    baseColorTexture so albedo texture detail is preserved in shadowed areas.
DEFAULT_SHADE_DARKEN_FACTOR = 0.70

# 2. shadingShiftFactor:
#    VRM 1.0 VRMC_materials_mtoon spec default is 0.0, which centers the
#    lit-to-shade transition at the physical Lambertian terminator (N·L = 0),
#    matching the source standard glTF material's light/shadow hemisphere.
DEFAULT_SHADING_SHIFT_FACTOR = 0.0

# 3. shadingToonyFactor:
#    VRM 1.0 spec default is 0.9: produces a crisp 2-tone cel transition
#    (N·L in [-0.1, +0.1] around shadingShiftFactor) without hard aliasing.
DEFAULT_SHADING_TOONY_FACTOR = 0.9

# 4. giEqualizationFactor:
#    VRM 1.0 spec default is 0.9: equalizes ambient / GI illumination so
#    shadows remain stable and legible across varied lighting environments.
DEFAULT_GI_EQUALIZATION_FACTOR = 0.9

# 5. outlineWidthMode / outlineWidthFactor / outlineColorFactor /
#    outlineLightingMixFactor:
#    VRM 1.0 spec defaults to outlineWidthMode="none", outlineWidthFactor=0.0.
#    Standard glTF materials carry no outline intent, physical scale metadata,
#    or face-vs-body semantics; enabling inverted-hull outlines blindly risks
#    artifacts on faces, thin single-sided sheets, and BLEND surfaces.
#    Users can explicitly opt into worldCoordinates/screenCoordinates outlines
#    via options/CLI (BLEND materials still remain forced to "none" to avoid
#    alpha-sorting breakage).
#    outlineColorFactor is derived as shadeColorFactor * 0.5 (= base * 0.35 in
#    linear RGB, ~0.62 perceptual sRGB lightness) so that if an artist enables
#    outlines downstream, the outline color already harmonizes with the base
#    material rather than defaulting to harsh pure black.
DEFAULT_OUTLINE_WIDTH_MODE = "none"
DEFAULT_OUTLINE_WIDTH_FACTOR = 0.0
DEFAULT_OUTLINE_COLOR_DARKEN_FACTOR = 0.50
DEFAULT_OUTLINE_LIGHTING_MIX_FACTOR = 1.0
MAX_WORLD_OUTLINE_WIDTH_FACTOR = 0.05
MAX_SCREEN_OUTLINE_WIDTH_FACTOR = 0.10

# 6. Render / transparency / rim defaults (VRM 1.0 spec defaults):
DEFAULT_TRANSPARENT_WITH_Z_WRITE = False
DEFAULT_RENDER_QUEUE_OFFSET_NUMBER = 0
DEFAULT_PARAMETRIC_RIM_COLOR_FACTOR: tuple[float, float, float] = (0.0, 0.0, 0.0)

GLTF_DEFAULT_BASE_COLOR_FACTOR: tuple[float, float, float, float] = (
    1.0,
    1.0,
    1.0,
    1.0,
)
VALID_ALPHA_MODES = frozenset({"OPAQUE", "MASK", "BLEND"})
VALID_OUTLINE_WIDTH_MODES = frozenset(
    {"none", "worldCoordinates", "screenCoordinates"}
)

# Shader names in extras.shader that represent standard glTF / PBR materials
# eligible for standard-to-MToon default conversion.
STANDARD_PBR_SHADER_NAMES = frozenset(
    {
        "standard",
        "gltf",
        "gltf/pbr",
        "pbrmetallicroughness",
        "gltf/pbrmetallicroughness",
        "principled bsdf",
        "universal render pipeline/lit",
        "urp/lit",
        "hdrp/lit",
        "lit",
        "autodesk interactive",
    }
)

# PBR-only glTF material extensions that have no counterpart in VRM 1.0 MToon.
DROPPED_PBR_EXTENSIONS: dict[str, str] = {
    "KHR_materials_clearcoat": (
        "VRMC_materials_mtoon does not support PBR clearcoat layer shading."
    ),
    "KHR_materials_sheen": (
        "VRMC_materials_mtoon does not support PBR fabric sheen shading."
    ),
    "KHR_materials_transmission": (
        "VRMC_materials_mtoon does not support physical refractive transmission."
    ),
    "KHR_materials_volume": (
        "VRMC_materials_mtoon does not support volumetric absorption/thickness."
    ),
    "KHR_materials_ior": (
        "VRMC_materials_mtoon does not use physical index-of-refraction Fresnel."
    ),
    "KHR_materials_specular": (
        "VRMC_materials_mtoon does not use PBR dielectric specular workflow."
    ),
    "KHR_materials_iridescence": (
        "VRMC_materials_mtoon does not support thin-film iridescence."
    ),
    "KHR_materials_anisotropy": (
        "VRMC_materials_mtoon does not support anisotropic microfacet specular."
    ),
    "KHR_materials_dispersion": (
        "VRMC_materials_mtoon does not support chromatic dispersion."
    ),
}

# Material extensions compatible with VRM 1.0 MToon and preserved as-is.
PRESERVED_COMPATIBLE_EXTENSIONS: dict[str, str] = {
    "KHR_materials_emissive_strength": (
        "VRM 1.0 MToon supports HDR emission multiplier via "
        "KHR_materials_emissive_strength; preserved verbatim."
    ),
}

# Documented catalog of all derivation rules (exposed in code and in reports).
DERIVATION_RULES: dict[str, dict[str, str]] = {
    "specVersion": {
        "rule_id": "spec_version_vrm_1_0",
        "basis": "VRMC_materials_mtoon 1.0 specification (mandatory field)",
        "formula": "'1.0'",
        "rationale": "Identifies VRM 1.0 MToon material schema version.",
    },
    "transparentWithZWrite": {
        "rule_id": "default_transparent_with_z_write",
        "basis": "glTF alphaMode and VRMC_materials_mtoon 1.0 spec default",
        "formula": "config.transparent_with_z_write (default: false; false for non-BLEND)",
        "rationale": (
            "Disabling Z-write on transparent materials avoids depth clipping "
            "artifacts unless explicitly enabled; irrelevant for OPAQUE/MASK."
        ),
    },
    "renderQueueOffsetNumber": {
        "rule_id": "default_render_queue_offset",
        "basis": "VRMC_materials_mtoon 1.0 spec default",
        "formula": "config.render_queue_offset_number (default: 0, range [-9, 9])",
        "rationale": (
            "Neutral render queue offset because scene-level draw-order "
            "intent cannot be inferred from a standalone material definition."
        ),
    },
    "shadeColorFactor": {
        "rule_id": "derive_shade_color_from_base_color",
        "basis": "pbrMetallicRoughness.baseColorFactor (or glTF default [1, 1, 1, 1])",
        "formula": "clamp(baseColorFactor[i] * shade_darken_factor, 0.0, 1.0) for i in (0, 1, 2)",
        "rationale": (
            "Scales linear RGB by 0.70 (~0.85 perceptual sRGB lightness, ~15% "
            "darker) while preserving exact hue/chromaticity across arbitrary "
            "albedo colors."
        ),
    },
    "shadeMultiplyTexture": {
        "rule_id": "mirror_base_color_texture_to_shade",
        "basis": "pbrMetallicRoughness.baseColorTexture (when present)",
        "formula": "deepcopy(pbrMetallicRoughness.baseColorTexture)",
        "rationale": (
            "Reuses the base color texture in shadow regions so texture "
            "details remain visible instead of flattening to a uniform color."
        ),
    },
    "shadingShiftFactor": {
        "rule_id": "default_shading_shift",
        "basis": "VRMC_materials_mtoon 1.0 spec default and Lambertian terminator",
        "formula": "config.shading_shift_factor (default: 0.0, range [-1.0, 1.0])",
        "rationale": (
            "Centers the toon lit/shade boundary at N·L = 0, matching the "
            "physical terminator of the source standard glTF material."
        ),
    },
    "shadingToonyFactor": {
        "rule_id": "default_shading_toony",
        "basis": "VRMC_materials_mtoon 1.0 spec default",
        "formula": "config.shading_toony_factor (default: 0.9, range [0.0, 1.0])",
        "rationale": (
            "Provides a distinct 2-tone cel transition band (N·L +/- 0.1) "
            "while avoiding hard aliasing artifacts of 1.0."
        ),
    },
    "giEqualizationFactor": {
        "rule_id": "default_gi_equalization",
        "basis": "VRMC_materials_mtoon 1.0 spec default",
        "formula": "config.gi_equalization_factor (default: 0.9, range [0.0, 1.0])",
        "rationale": (
            "Flattens ambient/GI directional variance so toon shading stays "
            "consistent across lighting environments."
        ),
    },
    "parametricRimColorFactor": {
        "rule_id": "disable_parametric_rim_by_default",
        "basis": "VRMC_materials_mtoon 1.0 spec default (no rim light in glTF PBR)",
        "formula": "[0.0, 0.0, 0.0]",
        "rationale": (
            "Standard glTF PBR materials carry no rim lighting intent, so "
            "parametric rim emission is explicitly disabled."
        ),
    },
    "outlineWidthMode": {
        "rule_id": "derive_outline_width_mode",
        "basis": "glTF alphaMode and VRMC_materials_mtoon 1.0 spec default",
        "formula": "'none' if alphaMode == 'BLEND' else config.outline_width_mode (default: 'none')",
        "rationale": (
            "Defaults to 'none' because standard glTF materials lack outline "
            "intent and mesh-scale/part semantics (avoiding face and thin-mesh "
            "artifacts). Always forced to 'none' on BLEND materials."
        ),
    },
    "outlineWidthFactor": {
        "rule_id": "derive_outline_width_factor",
        "basis": "Resolved outlineWidthMode and config.outline_width_factor",
        "formula": "0.0 if outlineWidthMode == 'none' else config.outline_width_factor",
        "rationale": (
            "Zero when outlines are disabled ('none'); otherwise uses the "
            "configured width bounded to a safe range."
        ),
    },
    "outlineColorFactor": {
        "rule_id": "derive_outline_color_from_shade_color",
        "basis": "Derived shadeColorFactor (and config.outline_color_darken_factor)",
        "formula": "clamp(shadeColorFactor[i] * outline_color_darken_factor, 0.0, 1.0) for i in (0, 1, 2)",
        "rationale": (
            "Produces a darker, hue-harmonized outline color (~base * 0.35 "
            "linear) ready if an artist enables outlines downstream, avoiding "
            "harsh pure black."
        ),
    },
    "outlineLightingMixFactor": {
        "rule_id": "default_outline_lighting_mix",
        "basis": "VRMC_materials_mtoon 1.0 spec default",
        "formula": "config.outline_lighting_mix_factor (default: 1.0, range [0.0, 1.0])",
        "rationale": (
            "Ensures outlines respond to scene lighting rather than glowing "
            "unnaturally in dark environments."
        ),
    },
}


class MToonValidationError(ValueError):
    """Raised when glTF input, conversion options, or CLI paths fail validation."""


@dataclass(frozen=True)
class MToonConversionOptions:
    """Configurable derivation parameters for standard-to-MToon conversion."""

    shade_darken_factor: float = DEFAULT_SHADE_DARKEN_FACTOR
    shading_shift_factor: float = DEFAULT_SHADING_SHIFT_FACTOR
    shading_toony_factor: float = DEFAULT_SHADING_TOONY_FACTOR
    gi_equalization_factor: float = DEFAULT_GI_EQUALIZATION_FACTOR
    outline_width_mode: str = DEFAULT_OUTLINE_WIDTH_MODE
    outline_width_factor: float = DEFAULT_OUTLINE_WIDTH_FACTOR
    outline_color_darken_factor: float = DEFAULT_OUTLINE_COLOR_DARKEN_FACTOR
    outline_lighting_mix_factor: float = DEFAULT_OUTLINE_LIGHTING_MIX_FACTOR
    transparent_with_z_write: bool = DEFAULT_TRANSPARENT_WITH_Z_WRITE
    render_queue_offset_number: int = DEFAULT_RENDER_QUEUE_OFFSET_NUMBER

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _is_int_not_bool(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _clamp01(value: float) -> float:
    if value < 0.0:
        return 0.0
    if value > 1.0:
        return 1.0
    return value


def _round_float(value: float, digits: int = 6) -> float:
    rounded = round(float(value), digits)
    # Normalize -0.0 to 0.0 for clean JSON output.
    return 0.0 if rounded == 0.0 else rounded


def validate_options(options: MToonConversionOptions) -> None:
    """Validate ``MToonConversionOptions`` parameter types and bounds."""
    if not isinstance(options, MToonConversionOptions):
        raise MToonValidationError(
            "options must be an MToonConversionOptions instance, "
            f"got {type(options).__name__}."
        )

    unit_fields = (
        ("shade_darken_factor", options.shade_darken_factor),
        ("shading_toony_factor", options.shading_toony_factor),
        ("gi_equalization_factor", options.gi_equalization_factor),
        ("outline_color_darken_factor", options.outline_color_darken_factor),
        ("outline_lighting_mix_factor", options.outline_lighting_mix_factor),
    )
    for name, val in unit_fields:
        if not _is_finite_number(val) or not (0.0 <= float(val) <= 1.0):
            raise MToonValidationError(
                f"Invalid option '{name}': must be a finite number in [0.0, 1.0], "
                f"got {val!r}."
            )

    if not _is_finite_number(options.shading_shift_factor) or not (
        -1.0 <= float(options.shading_shift_factor) <= 1.0
    ):
        raise MToonValidationError(
            "Invalid option 'shading_shift_factor': must be a finite number "
            f"in [-1.0, 1.0], got {options.shading_shift_factor!r}."
        )

    if options.outline_width_mode not in VALID_OUTLINE_WIDTH_MODES:
        raise MToonValidationError(
            "Invalid option 'outline_width_mode': must be one of "
            f"{sorted(VALID_OUTLINE_WIDTH_MODES)}, got {options.outline_width_mode!r}."
        )

    max_outline = (
        MAX_SCREEN_OUTLINE_WIDTH_FACTOR
        if options.outline_width_mode == "screenCoordinates"
        else MAX_WORLD_OUTLINE_WIDTH_FACTOR
    )
    if not _is_finite_number(options.outline_width_factor) or not (
        0.0 <= float(options.outline_width_factor) <= max_outline
    ):
        raise MToonValidationError(
            "Invalid option 'outline_width_factor': must be a finite number "
            f"in [0.0, {max_outline}], got {options.outline_width_factor!r}."
        )

    if not isinstance(options.transparent_with_z_write, bool):
        raise MToonValidationError(
            "Invalid option 'transparent_with_z_write': must be a bool, "
            f"got {type(options.transparent_with_z_write).__name__}."
        )

    if not _is_int_not_bool(options.render_queue_offset_number) or not (
        -9 <= options.render_queue_offset_number <= 9
    ):
        raise MToonValidationError(
            "Invalid option 'render_queue_offset_number': must be an int "
            f"in [-9, 9], got {options.render_queue_offset_number!r}."
        )


def _validate_texture_info(value: Any, path: str) -> None:
    if not isinstance(value, dict):
        raise MToonValidationError(
            f"Invalid glTF input: {path} must be an object (dict), "
            f"got {type(value).__name__}."
        )
    if "index" in value and value["index"] is not None:
        if not _is_int_not_bool(value["index"]) or value["index"] < 0:
            raise MToonValidationError(
                f"Invalid glTF input: {path}.index must be a non-negative "
                f"integer, got {value['index']!r}."
            )
    if "texCoord" in value and value["texCoord"] is not None:
        if not _is_int_not_bool(value["texCoord"]) or value["texCoord"] < 0:
            raise MToonValidationError(
                f"Invalid glTF input: {path}.texCoord must be a non-negative "
                f"integer, got {value['texCoord']!r}."
            )


def validate_gltf(gltf: Any) -> None:
    """Validate that ``gltf`` has valid glTF 2.0 JSON structure for materials.

    Raises ``MToonValidationError`` with a descriptive reason on missing
    ``materials`` or invalid field types.
    """
    if not isinstance(gltf, dict):
        raise MToonValidationError(
            f"glTF root must be a JSON object (dict), got {type(gltf).__name__}."
        )

    if "materials" not in gltf:
        raise MToonValidationError(
            "Invalid glTF input: required top-level key 'materials' is missing."
        )

    materials = gltf["materials"]
    if not isinstance(materials, list):
        raise MToonValidationError(
            "Invalid glTF input: 'materials' must be a list, "
            f"got {type(materials).__name__}."
        )

    for ext_list_key in ("extensionsUsed", "extensionsRequired"):
        if ext_list_key in gltf and gltf[ext_list_key] is not None:
            ext_list = gltf[ext_list_key]
            if not isinstance(ext_list, list) or not all(
                isinstance(item, str) for item in ext_list
            ):
                raise MToonValidationError(
                    f"Invalid glTF input: '{ext_list_key}' must be a list of strings."
                )

    for idx, mat in enumerate(materials):
        prefix = f"materials[{idx}]"
        if not isinstance(mat, dict):
            raise MToonValidationError(
                f"Invalid glTF input: {prefix} must be an object (dict), "
                f"got {type(mat).__name__}."
            )

        if "name" in mat and mat["name"] is not None:
            if not isinstance(mat["name"], str):
                raise MToonValidationError(
                    f"Invalid glTF input: {prefix}.name must be a string, "
                    f"got {type(mat['name']).__name__}."
                )

        if "alphaMode" in mat and mat["alphaMode"] is not None:
            if (
                not isinstance(mat["alphaMode"], str)
                or mat["alphaMode"] not in VALID_ALPHA_MODES
            ):
                raise MToonValidationError(
                    f"Invalid glTF input: {prefix}.alphaMode must be one of "
                    f"{sorted(VALID_ALPHA_MODES)}, got {mat['alphaMode']!r}."
                )

        if "alphaCutoff" in mat and mat["alphaCutoff"] is not None:
            if not _is_finite_number(mat["alphaCutoff"]) or float(mat["alphaCutoff"]) < 0.0:
                raise MToonValidationError(
                    f"Invalid glTF input: {prefix}.alphaCutoff must be a "
                    f"non-negative finite number, got {mat['alphaCutoff']!r}."
                )

        if "doubleSided" in mat and mat["doubleSided"] is not None:
            if not isinstance(mat["doubleSided"], bool):
                raise MToonValidationError(
                    f"Invalid glTF input: {prefix}.doubleSided must be a bool, "
                    f"got {type(mat['doubleSided']).__name__}."
                )

        if "pbrMetallicRoughness" in mat and mat["pbrMetallicRoughness"] is not None:
            pbr = mat["pbrMetallicRoughness"]
            if not isinstance(pbr, dict):
                raise MToonValidationError(
                    f"Invalid glTF input: {prefix}.pbrMetallicRoughness must be "
                    f"an object (dict), got {type(pbr).__name__}."
                )
            if "baseColorFactor" in pbr and pbr["baseColorFactor"] is not None:
                bcf = pbr["baseColorFactor"]
                if (
                    not isinstance(bcf, list)
                    or len(bcf) != 4
                    or not all(_is_finite_number(c) for c in bcf)
                ):
                    raise MToonValidationError(
                        f"Invalid glTF input: {prefix}.pbrMetallicRoughness."
                        "baseColorFactor must be a list of 4 finite numbers."
                    )
            if "baseColorTexture" in pbr and pbr["baseColorTexture"] is not None:
                _validate_texture_info(
                    pbr["baseColorTexture"],
                    f"{prefix}.pbrMetallicRoughness.baseColorTexture",
                )
            if "metallicFactor" in pbr and pbr["metallicFactor"] is not None:
                if not _is_finite_number(pbr["metallicFactor"]):
                    raise MToonValidationError(
                        f"Invalid glTF input: {prefix}.pbrMetallicRoughness."
                        f"metallicFactor must be a finite number, "
                        f"got {pbr['metallicFactor']!r}."
                    )
            if "roughnessFactor" in pbr and pbr["roughnessFactor"] is not None:
                if not _is_finite_number(pbr["roughnessFactor"]):
                    raise MToonValidationError(
                        f"Invalid glTF input: {prefix}.pbrMetallicRoughness."
                        f"roughnessFactor must be a finite number, "
                        f"got {pbr['roughnessFactor']!r}."
                    )
            if (
                "metallicRoughnessTexture" in pbr
                and pbr["metallicRoughnessTexture"] is not None
            ):
                _validate_texture_info(
                    pbr["metallicRoughnessTexture"],
                    f"{prefix}.pbrMetallicRoughness.metallicRoughnessTexture",
                )

        if "normalTexture" in mat and mat["normalTexture"] is not None:
            _validate_texture_info(mat["normalTexture"], f"{prefix}.normalTexture")
            if (
                "scale" in mat["normalTexture"]
                and mat["normalTexture"]["scale"] is not None
                and not _is_finite_number(mat["normalTexture"]["scale"])
            ):
                raise MToonValidationError(
                    f"Invalid glTF input: {prefix}.normalTexture.scale must be "
                    "a finite number."
                )

        if "occlusionTexture" in mat and mat["occlusionTexture"] is not None:
            _validate_texture_info(
                mat["occlusionTexture"], f"{prefix}.occlusionTexture"
            )
            if (
                "strength" in mat["occlusionTexture"]
                and mat["occlusionTexture"]["strength"] is not None
                and not _is_finite_number(mat["occlusionTexture"]["strength"])
            ):
                raise MToonValidationError(
                    f"Invalid glTF input: {prefix}.occlusionTexture.strength "
                    "must be a finite number."
                )

        if "emissiveTexture" in mat and mat["emissiveTexture"] is not None:
            _validate_texture_info(
                mat["emissiveTexture"], f"{prefix}.emissiveTexture"
            )

        if "emissiveFactor" in mat and mat["emissiveFactor"] is not None:
            ef = mat["emissiveFactor"]
            if (
                not isinstance(ef, list)
                or len(ef) != 3
                or not all(_is_finite_number(c) for c in ef)
            ):
                raise MToonValidationError(
                    f"Invalid glTF input: {prefix}.emissiveFactor must be a "
                    "list of 3 finite numbers."
                )

        if "extensions" in mat and mat["extensions"] is not None:
            exts = mat["extensions"]
            if not isinstance(exts, dict):
                raise MToonValidationError(
                    f"Invalid glTF input: {prefix}.extensions must be an object "
                    f"(dict), got {type(exts).__name__}."
                )
            if MTOON_EXTENSION_NAME in exts and not isinstance(
                exts[MTOON_EXTENSION_NAME], dict
            ):
                raise MToonValidationError(
                    f"Invalid glTF input: {prefix}.extensions."
                    f"{MTOON_EXTENSION_NAME} must be an object (dict)."
                )

        if "extras" in mat and mat["extras"] is not None:
            extras = mat["extras"]
            if not isinstance(extras, dict):
                raise MToonValidationError(
                    f"Invalid glTF input: {prefix}.extras must be an object "
                    f"(dict), got {type(extras).__name__}."
                )
            if "shader" in extras and extras["shader"] is not None:
                if not isinstance(extras["shader"], str):
                    raise MToonValidationError(
                        f"Invalid glTF input: {prefix}.extras.shader must be a "
                        f"string, got {type(extras['shader']).__name__}."
                    )


def derive_shade_color(
    base_color_rgb: Sequence[float],
    darken_factor: float = DEFAULT_SHADE_DARKEN_FACTOR,
) -> list[float]:
    """Derive MToon ``shadeColorFactor`` (linear RGB) from ``baseColorFactor`` RGB.

    Scales each linear RGB channel by ``darken_factor`` and clamps to ``[0, 1]``.
    With the default ``0.70``, linear radiance is scaled by 0.70 (~0.850 in
    perceptual sRGB lightness), preserving hue and chromaticity.
    """
    return [
        _round_float(_clamp01(float(channel) * float(darken_factor)))
        for channel in base_color_rgb[:3]
    ]


def derive_outline_color(
    shade_color_rgb: Sequence[float],
    darken_factor: float = DEFAULT_OUTLINE_COLOR_DARKEN_FACTOR,
) -> list[float]:
    """Derive MToon ``outlineColorFactor`` (linear RGB) from ``shadeColorFactor``.

    Scales each shade RGB channel by ``darken_factor`` (default 0.50 -> ~0.35 of
    base linear RGB) and clamps to ``[0, 1]``, yielding a color-harmonized dark
    outline rather than harsh pure black.
    """
    return [
        _round_float(_clamp01(float(channel) * float(darken_factor)))
        for channel in shade_color_rgb[:3]
    ]


def classify_material(material: Mapping[str, Any]) -> tuple[str, str, str]:
    """Classify a single glTF material as convertible, already_mtoon, or out_of_scope.

    Returns ``(status, reason_code, detail)`` where ``status`` is one of:
    - ``"already_mtoon"``
    - ``"out_of_scope"``
    - ``"convertible"``
    """
    extensions = material.get("extensions")
    if isinstance(extensions, Mapping):
        if MTOON_EXTENSION_NAME in extensions:
            return (
                "already_mtoon",
                "already_has_vrmc_materials_mtoon",
                (
                    "Material already defines extensions.VRMC_materials_mtoon; "
                    "left unchanged."
                ),
            )

    extras = material.get("extras")
    shader_raw = extras.get("shader") if isinstance(extras, Mapping) else None
    shader_stripped = shader_raw.strip() if isinstance(shader_raw, str) else ""
    shader_lower = shader_stripped.lower()

    if shader_lower and "mtoon" in shader_lower:
        return (
            "already_mtoon",
            "already_mtoon_shader_metadata",
            (
                f"Material extras.shader ({shader_stripped!r}) already indicates "
                "MToon (including VRM 0.x VRM/MToon); left unchanged to avoid "
                "overwriting MToon settings with standard PBR defaults."
            ),
        )

    if isinstance(extensions, Mapping):
        if "KHR_materials_unlit" in extensions:
            return (
                "out_of_scope",
                "khr_materials_unlit",
                (
                    "Material uses KHR_materials_unlit, which is intentionally "
                    "unlit and mutually exclusive with VRMC_materials_mtoon in "
                    "VRM 1.0; left unchanged."
                ),
            )
        if "KHR_materials_pbrSpecularGlossiness" in extensions:
            return (
                "out_of_scope",
                "unsupported_specular_glossiness",
                (
                    "Material uses legacy KHR_materials_pbrSpecularGlossiness "
                    "rather than standard metallic-roughness; left unchanged."
                ),
            )

    if shader_lower and shader_lower not in STANDARD_PBR_SHADER_NAMES:
        if "liltoon" in shader_lower:
            return (
                "out_of_scope",
                "dedicated_rule_shader_liltoon",
                (
                    f"Material declares extras.shader={shader_stripped!r}, which "
                    "should be converted via convert_rules.py / convert_apply.py "
                    "(rules/liltoon_to_mtoon.json) rather than generic PBR "
                    "defaults; left unchanged."
                ),
            )
        if "unlit" in shader_lower:
            return (
                "out_of_scope",
                "unlit_shader_metadata",
                (
                    f"Material declares unlit shader {shader_stripped!r}; "
                    "converting unlit materials to lit MToon is out of scope; "
                    "left unchanged."
                ),
            )
        return (
            "out_of_scope",
            "unsupported_custom_shader",
            (
                f"Material declares non-standard custom shader "
                f"{shader_stripped!r}, which is out of scope for standard glTF "
                "to MToon default generation; left unchanged."
            ),
        )

    if isinstance(material.get("pbrMetallicRoughness"), Mapping):
        return (
            "convertible",
            "standard_gltf_pbr_material",
            "Standard glTF pbrMetallicRoughness material converted to VRMC_materials_mtoon.",
        )
    return (
        "convertible",
        "bare_gltf_material",
        (
            "Bare glTF material (no explicit pbrMetallicRoughness) converted to "
            "VRMC_materials_mtoon using glTF 2.0 default baseColorFactor [1, 1, 1, 1]."
        ),
    )


def _convert_single_material(
    orig_material: dict[str, Any],
    index: int,
    options: MToonConversionOptions,
) -> tuple[dict[str, Any], dict[str, Any], set[str]]:
    """Convert one glTF material dict, returning (new_material, report, dropped_ext_names)."""
    mat_name = orig_material.get("name")
    status, reason_code, reason_detail = classify_material(orig_material)

    if status != "convertible":
        untouched = copy.deepcopy(orig_material)
        report: dict[str, Any] = {
            "index": index,
            "name": mat_name,
            "status": status,
            "reason": reason_code,
            "reason_detail": reason_detail,
            "preserved": [],
            "derived": [],
            "dropped": [],
            "warnings": [],
        }
        return untouched, report, set()

    material = copy.deepcopy(orig_material)
    preserved: list[dict[str, Any]] = []
    derived: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    warnings: list[str] = []
    dropped_ext_names: set[str] = set()

    # ------------------------------------------------------------------
    # 1. Inspect pbrMetallicRoughness: preserve color, drop PBR-only keys
    # ------------------------------------------------------------------
    pbr = material.get("pbrMetallicRoughness")
    has_explicit_base_color = False
    base_color_rgb: list[float] = list(GLTF_DEFAULT_BASE_COLOR_FACTOR[:3])
    base_color_basis = (
        "glTF 2.0 default baseColorFactor ([1.0, 1.0, 1.0, 1.0]) "
        "(pbrMetallicRoughness.baseColorFactor absent)"
    )
    base_color_texture_copy: dict[str, Any] | None = None

    if isinstance(pbr, dict):
        if "baseColorFactor" in pbr and pbr["baseColorFactor"] is not None:
            bcf = [float(c) for c in pbr["baseColorFactor"]]
            has_explicit_base_color = True
            base_color_rgb = bcf[:3]
            base_color_basis = f"pbrMetallicRoughness.baseColorFactor ({bcf})"
            if any(c < 0.0 or c > 1.0 for c in bcf):
                warnings.append(
                    "baseColorFactor contains component(s) outside [0.0, 1.0]; "
                    "preserved verbatim while derived MToon colors were clamped "
                    "to [0.0, 1.0]."
                )
            preserved.append(
                {
                    "source_path": "pbrMetallicRoughness.baseColorFactor",
                    "target_path": "pbrMetallicRoughness.baseColorFactor",
                    "value": copy.deepcopy(pbr["baseColorFactor"]),
                    "reason": "Source albedo baseColorFactor preserved verbatim for MToon lit color.",
                }
            )

        if "baseColorTexture" in pbr and pbr["baseColorTexture"] is not None:
            base_color_texture_copy = copy.deepcopy(pbr["baseColorTexture"])
            preserved.append(
                {
                    "source_path": "pbrMetallicRoughness.baseColorTexture",
                    "target_path": "pbrMetallicRoughness.baseColorTexture",
                    "value": copy.deepcopy(pbr["baseColorTexture"]),
                    "reason": "Source albedo baseColorTexture preserved verbatim for MToon lit texture.",
                }
            )

        if "metallicFactor" in pbr:
            metallic_val = pbr.pop("metallicFactor")
            dropped.append(
                {
                    "source_path": "pbrMetallicRoughness.metallicFactor",
                    "parameter": "metallicFactor",
                    "before": copy.deepcopy(metallic_val),
                    "after": None,
                    "category": "pbr_parameter",
                    "reason": (
                        "VRMC_materials_mtoon uses toon diffuse shading without "
                        "a PBR metallic workflow; metallicFactor has no MToon counterpart."
                    ),
                }
            )
            if _is_finite_number(metallic_val) and float(metallic_val) > 0.5:
                warnings.append(
                    f"High metallicFactor ({metallic_val}) was dropped; "
                    "metallic specular reflection will not be reproduced by MToon."
                )

        if "roughnessFactor" in pbr:
            roughness_val = pbr.pop("roughnessFactor")
            dropped.append(
                {
                    "source_path": "pbrMetallicRoughness.roughnessFactor",
                    "parameter": "roughnessFactor",
                    "before": copy.deepcopy(roughness_val),
                    "after": None,
                    "category": "pbr_parameter",
                    "reason": (
                        "VRMC_materials_mtoon does not use PBR microfacet "
                        "roughness; roughnessFactor has no MToon counterpart."
                    ),
                }
            )

        if "metallicRoughnessTexture" in pbr:
            mr_tex_val = pbr.pop("metallicRoughnessTexture")
            dropped.append(
                {
                    "source_path": "pbrMetallicRoughness.metallicRoughnessTexture",
                    "parameter": "metallicRoughnessTexture",
                    "before": copy.deepcopy(mr_tex_val),
                    "after": None,
                    "category": "pbr_texture",
                    "reason": (
                        "VRMC_materials_mtoon does not support metallicRoughnessTexture; "
                        "metallic/roughness map channels have no MToon counterpart."
                    ),
                }
            )

        # Clean up empty pbrMetallicRoughness if it only contained dropped PBR keys.
        if not pbr:
            del material["pbrMetallicRoughness"]

    # ------------------------------------------------------------------
    # 2. Top-level glTF material properties: preserve compatible, drop AO
    # ------------------------------------------------------------------
    if "occlusionTexture" in material:
        occ_val = material.pop("occlusionTexture")
        dropped.append(
            {
                "source_path": "occlusionTexture",
                "parameter": "occlusionTexture",
                "before": copy.deepcopy(occ_val),
                "after": None,
                "category": "pbr_texture",
                "reason": (
                    "VRMC_materials_mtoon does not evaluate glTF occlusionTexture "
                    "(ambient occlusion map)."
                ),
            }
        )

    preserved_top_level: tuple[tuple[str, str], ...] = (
        ("normalTexture", "VRM 1.0 MToon supports glTF normalTexture; preserved verbatim."),
        ("emissiveFactor", "VRM 1.0 MToon supports glTF emissiveFactor; preserved verbatim."),
        ("emissiveTexture", "VRM 1.0 MToon supports glTF emissiveTexture; preserved verbatim."),
        ("alphaMode", "VRM 1.0 MToon supports glTF alphaMode; preserved verbatim."),
        ("alphaCutoff", "VRM 1.0 MToon supports glTF alphaCutoff; preserved verbatim."),
        ("doubleSided", "VRM 1.0 MToon supports glTF doubleSided; preserved verbatim."),
    )
    for key, reason in preserved_top_level:
        if key in material and material[key] is not None:
            preserved.append(
                {
                    "source_path": key,
                    "target_path": key,
                    "value": copy.deepcopy(material[key]),
                    "reason": reason,
                }
            )

    # ------------------------------------------------------------------
    # 3. Material extensions: drop PBR-only extensions, keep compatible
    # ------------------------------------------------------------------
    extensions = material.get("extensions")
    if isinstance(extensions, dict):
        for ext_key in list(extensions.keys()):
            if ext_key in DROPPED_PBR_EXTENSIONS:
                ext_val = extensions.pop(ext_key)
                dropped_ext_names.add(ext_key)
                dropped.append(
                    {
                        "source_path": f"extensions.{ext_key}",
                        "parameter": ext_key,
                        "before": copy.deepcopy(ext_val),
                        "after": None,
                        "category": "pbr_extension",
                        "reason": DROPPED_PBR_EXTENSIONS[ext_key],
                    }
                )
            elif ext_key in PRESERVED_COMPATIBLE_EXTENSIONS:
                preserved.append(
                    {
                        "source_path": f"extensions.{ext_key}",
                        "target_path": f"extensions.{ext_key}",
                        "value": copy.deepcopy(extensions[ext_key]),
                        "reason": PRESERVED_COMPATIBLE_EXTENSIONS[ext_key],
                    }
                )
            else:
                warnings.append(
                    f"Unrecognized material extension {ext_key!r} preserved "
                    "as-is because MToon compatibility is unknown."
                )
    else:
        extensions = {}
        material["extensions"] = extensions

    # ------------------------------------------------------------------
    # 4. Derive VRMC_materials_mtoon 1.0 parameters with explicit basis
    # ------------------------------------------------------------------
    alpha_mode = material.get("alphaMode") or "OPAQUE"

    def _record_derived(
        param: str,
        value: Any,
        rule_id: str,
        basis: str,
        rationale: str,
    ) -> None:
        mtoon[param] = copy.deepcopy(value)
        derived.append(
            {
                "parameter": param,
                "target_path": f"extensions.{MTOON_EXTENSION_NAME}.{param}",
                "before": None,
                "after": copy.deepcopy(value),
                "rule_id": rule_id,
                "basis": basis,
                "rationale": rationale,
            }
        )

    mtoon: dict[str, Any] = {}

    _record_derived(
        "specVersion",
        MTOON_SPEC_VERSION,
        DERIVATION_RULES["specVersion"]["rule_id"],
        "VRMC_materials_mtoon 1.0 specification",
        DERIVATION_RULES["specVersion"]["rationale"],
    )

    transparent_z_write = (
        options.transparent_with_z_write if alpha_mode == "BLEND" else False
    )
    _record_derived(
        "transparentWithZWrite",
        transparent_z_write,
        DERIVATION_RULES["transparentWithZWrite"]["rule_id"],
        f"alphaMode={alpha_mode!r}, config.transparent_with_z_write={options.transparent_with_z_write}",
        (
            "Enabled per configuration on BLEND material."
            if transparent_z_write
            else "False per VRMC_materials_mtoon 1.0 default (avoids depth-clipping artifacts on BLEND; unused for OPAQUE/MASK)."
        ),
    )

    _record_derived(
        "renderQueueOffsetNumber",
        options.render_queue_offset_number,
        DERIVATION_RULES["renderQueueOffsetNumber"]["rule_id"],
        f"config.render_queue_offset_number={options.render_queue_offset_number}",
        DERIVATION_RULES["renderQueueOffsetNumber"]["rationale"],
    )

    shade_color = derive_shade_color(base_color_rgb, options.shade_darken_factor)
    _record_derived(
        "shadeColorFactor",
        shade_color,
        DERIVATION_RULES["shadeColorFactor"]["rule_id"],
        f"{base_color_basis}; shade_darken_factor={options.shade_darken_factor}",
        (
            f"Derived as clamp(baseColorFactor.rgb * {options.shade_darken_factor}, 0.0, 1.0) "
            "in linear RGB (~15% perceptual sRGB lightness reduction at default 0.70, "
            "hue-preserving)."
            if has_explicit_base_color
            else (
                f"Derived from glTF default baseColorFactor [1.0, 1.0, 1.0] * "
                f"{options.shade_darken_factor} in linear RGB."
            )
        ),
    )

    if base_color_texture_copy is not None:
        _record_derived(
            "shadeMultiplyTexture",
            base_color_texture_copy,
            DERIVATION_RULES["shadeMultiplyTexture"]["rule_id"],
            "pbrMetallicRoughness.baseColorTexture",
            DERIVATION_RULES["shadeMultiplyTexture"]["rationale"],
        )

    shading_shift = _round_float(options.shading_shift_factor)
    _record_derived(
        "shadingShiftFactor",
        shading_shift,
        DERIVATION_RULES["shadingShiftFactor"]["rule_id"],
        f"VRMC_materials_mtoon 1.0 spec default (config.shading_shift_factor={shading_shift})",
        DERIVATION_RULES["shadingShiftFactor"]["rationale"],
    )

    shading_toony = _round_float(options.shading_toony_factor)
    _record_derived(
        "shadingToonyFactor",
        shading_toony,
        DERIVATION_RULES["shadingToonyFactor"]["rule_id"],
        f"VRMC_materials_mtoon 1.0 spec default (config.shading_toony_factor={shading_toony})",
        DERIVATION_RULES["shadingToonyFactor"]["rationale"],
    )

    gi_eq = _round_float(options.gi_equalization_factor)
    _record_derived(
        "giEqualizationFactor",
        gi_eq,
        DERIVATION_RULES["giEqualizationFactor"]["rule_id"],
        f"VRMC_materials_mtoon 1.0 spec default (config.gi_equalization_factor={gi_eq})",
        DERIVATION_RULES["giEqualizationFactor"]["rationale"],
    )

    _record_derived(
        "parametricRimColorFactor",
        list(DEFAULT_PARAMETRIC_RIM_COLOR_FACTOR),
        DERIVATION_RULES["parametricRimColorFactor"]["rule_id"],
        "VRMC_materials_mtoon 1.0 spec default (source glTF PBR has no rim light)",
        DERIVATION_RULES["parametricRimColorFactor"]["rationale"],
    )

    if alpha_mode == "BLEND" and options.outline_width_mode != "none":
        resolved_outline_mode = "none"
        resolved_outline_width = 0.0
        outline_mode_basis = (
            f"alphaMode='BLEND' overrode config.outline_width_mode="
            f"{options.outline_width_mode!r}"
        )
        outline_mode_rationale = (
            "Forced to 'none' on alphaMode='BLEND' material because inverted-hull "
            "outlines cause alpha-sorting artifacts on semi-transparent surfaces."
        )
        warnings.append(
            f"Requested outlineWidthMode={options.outline_width_mode!r} was "
            "forced to 'none' because material uses alphaMode='BLEND'."
        )
    else:
        resolved_outline_mode = options.outline_width_mode
        resolved_outline_width = (
            0.0
            if resolved_outline_mode == "none"
            else _round_float(options.outline_width_factor)
        )
        outline_mode_basis = (
            f"alphaMode={alpha_mode!r}, config.outline_width_mode="
            f"{options.outline_width_mode!r}"
        )
        outline_mode_rationale = DERIVATION_RULES["outlineWidthMode"]["rationale"]

    _record_derived(
        "outlineWidthMode",
        resolved_outline_mode,
        DERIVATION_RULES["outlineWidthMode"]["rule_id"],
        outline_mode_basis,
        outline_mode_rationale,
    )

    _record_derived(
        "outlineWidthFactor",
        resolved_outline_width,
        DERIVATION_RULES["outlineWidthFactor"]["rule_id"],
        (
            f"outlineWidthMode={resolved_outline_mode!r}, "
            f"config.outline_width_factor={options.outline_width_factor}"
        ),
        (
            "Set to 0.0 because outlineWidthMode is 'none'."
            if resolved_outline_mode == "none"
            else (
                f"Set to configured {resolved_outline_width} for "
                f"outlineWidthMode={resolved_outline_mode!r}."
            )
        ),
    )

    outline_color = derive_outline_color(
        shade_color, options.outline_color_darken_factor
    )
    _record_derived(
        "outlineColorFactor",
        outline_color,
        DERIVATION_RULES["outlineColorFactor"]["rule_id"],
        (
            f"shadeColorFactor ({shade_color}); "
            f"outline_color_darken_factor={options.outline_color_darken_factor}"
        ),
        (
            f"Derived as clamp(shadeColorFactor * {options.outline_color_darken_factor}, "
            "0.0, 1.0) in linear RGB for a hue-harmonized dark outline."
        ),
    )

    outline_lighting_mix = _round_float(options.outline_lighting_mix_factor)
    _record_derived(
        "outlineLightingMixFactor",
        outline_lighting_mix,
        DERIVATION_RULES["outlineLightingMixFactor"]["rule_id"],
        (
            "VRMC_materials_mtoon 1.0 spec default "
            f"(config.outline_lighting_mix_factor={outline_lighting_mix})"
        ),
        DERIVATION_RULES["outlineLightingMixFactor"]["rationale"],
    )

    extensions[MTOON_EXTENSION_NAME] = mtoon

    mat_report: dict[str, Any] = {
        "index": index,
        "name": mat_name,
        "status": "converted",
        "reason": reason_code,
        "reason_detail": reason_detail,
        "preserved": preserved,
        "derived": derived,
        "dropped": dropped,
        "warnings": warnings,
    }
    return material, mat_report, dropped_ext_names


def _material_uses_extension(material: Mapping[str, Any], ext_name: str) -> bool:
    exts = material.get("extensions")
    return isinstance(exts, Mapping) and ext_name in exts


def convert_gltf_to_mtoon(
    gltf: Any,
    options: MToonConversionOptions | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Convert standard glTF materials in ``gltf`` to VRM 1.0 ``VRMC_materials_mtoon``.

    Never mutates ``gltf``. Returns ``(converted_gltf, diff_report)``, where
    neither shares mutable references with ``gltf``.
    """
    validate_gltf(gltf)
    resolved_options = options if options is not None else MToonConversionOptions()
    validate_options(resolved_options)

    converted = copy.deepcopy(gltf)
    converted_materials: list[dict[str, Any]] = []
    material_reports: list[dict[str, Any]] = []
    already_mtoon_entries: list[dict[str, Any]] = []
    out_of_scope_entries: list[dict[str, Any]] = []
    all_dropped_ext_names: set[str] = set()

    converted_count = 0
    total_derived = 0
    total_preserved = 0
    total_dropped = 0
    total_warnings = 0

    for idx, mat in enumerate(converted["materials"]):
        new_mat, mat_report, dropped_exts = _convert_single_material(
            mat, idx, resolved_options
        )
        converted_materials.append(new_mat)
        material_reports.append(mat_report)
        all_dropped_ext_names.update(dropped_exts)

        status = mat_report["status"]
        if status == "converted":
            converted_count += 1
        elif status == "already_mtoon":
            already_mtoon_entries.append(
                {
                    "index": idx,
                    "name": mat_report["name"],
                    "reason": mat_report["reason"],
                    "detail": mat_report["reason_detail"],
                }
            )
        elif status == "out_of_scope":
            out_of_scope_entries.append(
                {
                    "index": idx,
                    "name": mat_report["name"],
                    "reason": mat_report["reason"],
                    "detail": mat_report["reason_detail"],
                }
            )

        total_derived += len(mat_report["derived"])
        total_preserved += len(mat_report["preserved"])
        total_dropped += len(mat_report["dropped"])
        total_warnings += len(mat_report["warnings"])

    converted["materials"] = converted_materials

    # Synchronize top-level extensionsUsed / extensionsRequired.
    added_extensions: list[str] = []
    removed_extensions: list[str] = []

    if converted_count > 0:
        ext_used = converted.get("extensionsUsed")
        if ext_used is None:
            converted["extensionsUsed"] = [MTOON_EXTENSION_NAME]
            added_extensions.append(MTOON_EXTENSION_NAME)
        elif MTOON_EXTENSION_NAME not in ext_used:
            ext_used.append(MTOON_EXTENSION_NAME)
            added_extensions.append(MTOON_EXTENSION_NAME)

    if all_dropped_ext_names:
        unused_dropped = sorted(
            ext_name
            for ext_name in all_dropped_ext_names
            if not any(
                _material_uses_extension(m, ext_name) for m in converted_materials
            )
        )
        for ext_name in unused_dropped:
            removed_any = False
            for list_key in ("extensionsUsed", "extensionsRequired"):
                ext_list = converted.get(list_key)
                if isinstance(ext_list, list) and ext_name in ext_list:
                    remaining = [e for e in ext_list if e != ext_name]
                    if remaining:
                        converted[list_key] = remaining
                    else:
                        del converted[list_key]
                    removed_any = True
            if removed_any:
                removed_extensions.append(ext_name)

    diff_report: dict[str, Any] = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "target_extension": MTOON_EXTENSION_NAME,
        "target_spec_version": MTOON_SPEC_VERSION,
        "derivation_config": resolved_options.to_dict(),
        "derivation_rules": copy.deepcopy(DERIVATION_RULES),
        "summary": {
            "total_materials": len(converted_materials),
            "converted_materials": converted_count,
            "already_mtoon_materials": len(already_mtoon_entries),
            "out_of_scope_materials": len(out_of_scope_entries),
            "total_preserved_properties": total_preserved,
            "total_derived_parameters": total_derived,
            "total_dropped_properties": total_dropped,
            "warnings_count": total_warnings,
        },
        "extensions_used_changes": {
            "added": added_extensions,
            "removed": removed_extensions,
        },
        "materials": material_reports,
        "already_mtoon": already_mtoon_entries,
        "out_of_scope": out_of_scope_entries,
    }
    return converted, diff_report


def _paths_same(a: Path, b: Path) -> bool:
    return os.path.normcase(str(a.resolve())) == os.path.normcase(str(b.resolve()))


def _validate_cli_paths(input_path: Path, output_path: Path, report_path: Path) -> None:
    if _paths_same(input_path, output_path):
        raise MToonValidationError(
            f"Refusing to overwrite input file: output path '{output_path}' "
            f"resolves to input path '{input_path}'."
        )
    if _paths_same(input_path, report_path):
        raise MToonValidationError(
            f"Refusing to overwrite input file: report path '{report_path}' "
            f"resolves to input path '{input_path}'."
        )
    if _paths_same(output_path, report_path):
        raise MToonValidationError(
            f"Output path '{output_path}' and report path '{report_path}' "
            "must be distinct files."
        )


def dry_run_mtoon_file(
    input_path: str | Path,
    output_path: str | Path,
    report_path: str | Path,
    *,
    options: MToonConversionOptions | None = None,
    indent: int = 2,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Read a glTF JSON file, convert standard materials to MToon, and write outputs.

    Never overwrites ``input_path``. On any read, parse, validation, or
    serialization error, raises ``MToonValidationError`` without creating or
    modifying any output files.
    """
    in_path = Path(input_path)
    out_path = Path(output_path)
    rep_path = Path(report_path)

    _validate_cli_paths(in_path, out_path, rep_path)
    if options is not None:
        validate_options(options)

    try:
        raw_text = in_path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise MToonValidationError(
            f"Failed to read input glTF JSON '{in_path}': {exc}"
        ) from exc

    try:
        gltf_data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise MToonValidationError(
            f"Invalid JSON in input file '{in_path}' "
            f"(line {exc.lineno}, col {exc.colno}): {exc.msg}"
        ) from exc

    converted_gltf, diff_report = convert_gltf_to_mtoon(gltf_data, options=options)

    # Serialize completely in memory before touching disk.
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
        raise MToonValidationError(
            f"Failed to serialize MToon conversion output to JSON: {exc}"
        ) from exc

    out_path.parent.mkdir(parents=True, exist_ok=True)
    rep_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(converted_text, encoding="utf-8")
    rep_path.write_text(report_text, encoding="utf-8")

    return converted_gltf, diff_report


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="convert_mtoon.py",
        description=(
            "Convert standard glTF 2.0 metallic-roughness or bare materials "
            "to VRM 1.0 VRMC_materials_mtoon with documented default "
            "derivations. Writes converted glTF JSON and a diff report JSON "
            "without modifying the input file."
        ),
    )
    parser.add_argument(
        "input",
        help="Path to the input glTF JSON file.",
    )
    parser.add_argument(
        "-o",
        "--output",
        default=None,
        help=(
            "Output path for the MToon-converted glTF JSON "
            "(default: <input_dir>/<input_stem>.mtoon.json)."
        ),
    )
    parser.add_argument(
        "--report",
        default=None,
        help=(
            "Output path for the conversion diff report JSON "
            "(default: <input_dir>/<input_stem>.mtoon_report.json)."
        ),
    )
    parser.add_argument(
        "--shade-darken",
        type=float,
        default=DEFAULT_SHADE_DARKEN_FACTOR,
        help=(
            "Linear RGB scale factor applied to baseColorFactor to derive "
            f"shadeColorFactor (default: {DEFAULT_SHADE_DARKEN_FACTOR})."
        ),
    )
    parser.add_argument(
        "--shading-shift",
        type=float,
        default=DEFAULT_SHADING_SHIFT_FACTOR,
        help=(
            "MToon shadingShiftFactor in [-1.0, 1.0] "
            f"(default: {DEFAULT_SHADING_SHIFT_FACTOR})."
        ),
    )
    parser.add_argument(
        "--shading-toony",
        type=float,
        default=DEFAULT_SHADING_TOONY_FACTOR,
        help=(
            "MToon shadingToonyFactor in [0.0, 1.0] "
            f"(default: {DEFAULT_SHADING_TOONY_FACTOR})."
        ),
    )
    parser.add_argument(
        "--gi-equalization",
        type=float,
        default=DEFAULT_GI_EQUALIZATION_FACTOR,
        help=(
            "MToon giEqualizationFactor in [0.0, 1.0] "
            f"(default: {DEFAULT_GI_EQUALIZATION_FACTOR})."
        ),
    )
    parser.add_argument(
        "--outline-mode",
        choices=sorted(VALID_OUTLINE_WIDTH_MODES),
        default=DEFAULT_OUTLINE_WIDTH_MODE,
        help=(
            "MToon outlineWidthMode for non-BLEND materials "
            f"(default: {DEFAULT_OUTLINE_WIDTH_MODE})."
        ),
    )
    parser.add_argument(
        "--outline-width",
        type=float,
        default=DEFAULT_OUTLINE_WIDTH_FACTOR,
        help=(
            "MToon outlineWidthFactor when outline-mode is enabled "
            f"(default: {DEFAULT_OUTLINE_WIDTH_FACTOR})."
        ),
    )
    parser.add_argument(
        "--outline-darken",
        type=float,
        default=DEFAULT_OUTLINE_COLOR_DARKEN_FACTOR,
        help=(
            "Linear RGB scale factor applied to shadeColorFactor to derive "
            f"outlineColorFactor (default: {DEFAULT_OUTLINE_COLOR_DARKEN_FACTOR})."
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
        else in_path.with_name(f"{in_path.stem}.mtoon.json")
    )
    rep_path = (
        Path(args.report)
        if args.report is not None
        else in_path.with_name(f"{in_path.stem}.mtoon_report.json")
    )

    options = MToonConversionOptions(
        shade_darken_factor=args.shade_darken,
        shading_shift_factor=args.shading_shift,
        shading_toony_factor=args.shading_toony,
        gi_equalization_factor=args.gi_equalization,
        outline_width_mode=args.outline_mode,
        outline_width_factor=args.outline_width,
        outline_color_darken_factor=args.outline_darken,
    )

    try:
        _, diff_report = dry_run_mtoon_file(
            input_path=in_path,
            output_path=out_path,
            report_path=rep_path,
            options=options,
            indent=args.indent,
        )
    except (MToonValidationError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    summary = diff_report["summary"]
    print(
        f"MToon conversion complete: "
        f"{summary['converted_materials']}/{summary['total_materials']} converted, "
        f"{summary['already_mtoon_materials']} already MToon, "
        f"{summary['out_of_scope_materials']} out of scope "
        f"({summary['total_preserved_properties']} preserved, "
        f"{summary['total_derived_parameters']} derived, "
        f"{summary['total_dropped_properties']} dropped)."
    )
    print(f"Converted JSON: {out_path}")
    print(f"Diff report:    {rep_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
