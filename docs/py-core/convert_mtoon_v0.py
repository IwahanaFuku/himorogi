"""Carry VRM 0.x MToon settings over to VRM 1.0 ``VRMC_materials_mtoon``.

A VRM 0.x file keeps MToon parameters in ``extensions.VRM.materialProperties``
(one entry per glTF material, same order); the glTF material itself only holds
an unlit fallback. The version conversion removes ``extensions.VRM``, so the
settings have to move to the materials at that moment.

The formulas follow UniVRM's own migration (``MigrationMToonMaterial``,
``Vrm0XMToonValue`` and ``MToon10Migrator``), and the defaults for missing
properties are the ones declared in the MToon 0.x shader:
- colors are stored as sRGB and become linear, except ``_EmissionColor``
- the 0.x shading range ``[shift, lerp(1, shift, toony)]`` becomes
  ``shadingShiftFactor = -center`` and ``shadingToonyFactor = 1 - half width``
- ``giEqualizationFactor = 1 - _IndirectLightIntensity``
- outline width: centimeters to meters, or percent of half the screen height to
  a ratio of the full height
- UV rotation: turns to radians per second; vertical scroll changes direction
- MToon 0.x samples every texture with ``_MainTex_ST``, which becomes
  ``KHR_texture_transform`` with a top-left origin
- render queues keep their relative order inside the range VRM 1.0 allows

Values without a VRM 1.0 counterpart are returned as notes; nothing is dropped
silently. Standard library only; no network access.
"""

from __future__ import annotations

import copy
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

MTOON_V0_SHADER = "VRM/MToon"
MTOON_EXTENSION_NAME = "VRMC_materials_mtoon"
UNLIT_EXTENSION_NAME = "KHR_materials_unlit"
TEXTURE_TRANSFORM_EXTENSION_NAME = "KHR_texture_transform"
EMISSIVE_STRENGTH_EXTENSION_NAME = "KHR_materials_emissive_strength"

_BLOCKS = ("floatProperties", "vectorProperties", "textureProperties")
_MAX_QUEUE_OFFSET = 9

_FLOAT_DEFAULTS: dict[str, float] = {
    "_Cutoff": 0.5,
    "_BumpScale": 1.0,
    "_ShadeShift": 0.0,
    "_ShadeToony": 0.9,
    "_IndirectLightIntensity": 0.1,
    "_RimFresnelPower": 1.0,
    "_RimLift": 0.0,
    "_OutlineWidth": 0.5,
    "_OutlineLightingMix": 1.0,
    "_UvAnimScrollX": 0.0,
    "_UvAnimScrollY": 0.0,
    "_UvAnimRotation": 0.0,
    "_BlendMode": 0.0,
    "_CullMode": 2.0,
    "_OutlineWidthMode": 0.0,
    "_OutlineColorMode": 0.0,
}
_COLOR_DEFAULTS: dict[str, tuple[float, ...]] = {
    "_Color": (1.0, 1.0, 1.0, 1.0),
    "_ShadeColor": (0.97, 0.81, 0.86, 1.0),
    "_RimColor": (0.0, 0.0, 0.0, 1.0),
    "_EmissionColor": (0.0, 0.0, 0.0, 1.0),
    "_OutlineColor": (0.0, 0.0, 0.0, 1.0),
}

# Unity derives these from the settings above, so they carry no information.
_DERIVED_FLOATS = frozenset(
    {"_SrcBlend", "_DstBlend", "_ZWrite", "_AlphaToMask", "_OutlineCullMode", "_MToonVersion"}
)

# No VRM 1.0 counterpart. The value listed here has no effect in the 0.x shader.
_LOST_FLOATS: dict[str, tuple[float, str]] = {
    "_ReceiveShadowRate": (1.0, "VRM 1.0 MToon has no per-material shadow receiving rate."),
    "_ShadingGradeRate": (1.0, "VRM 1.0 MToon replaces the shading grade with a shading shift texture."),
    "_LightColorAttenuation": (0.0, "VRM 1.0 MToon has no light color attenuation."),
    "_DebugMode": (0.0, "The MToon 0.x debug view does not exist in VRM 1.0."),
}
_LOST_TEXTURES: dict[str, str] = {
    "_ReceiveShadowTexture": "VRM 1.0 MToon has no shadow receiving texture.",
    "_ShadingGradeTexture": (
        "VRM 1.0 MToon uses a shading shift texture, whose values mean something else."
    ),
}
_KNOWN_TEXTURES = frozenset(
    {
        "_MainTex",
        "_ShadeTexture",
        "_BumpMap",
        "_EmissionMap",
        "_RimTexture",
        "_SphereAdd",
        "_OutlineWidthTexture",
        "_UvAnimMaskTexture",
    }
)

_RENDER_MODES = ("OPAQUE", "MASK", "BLEND", "BLEND")
_TRANSPARENT = 2
_TRANSPARENT_WITH_Z_WRITE = 3
# Queue the shader uses when the entry stores -1 ("from shader").
_DEFAULT_QUEUES = {_TRANSPARENT: 3000, _TRANSPARENT_WITH_Z_WRITE: 2501}


@dataclass
class MaterialMigration:
    """Outcome for one material. Paths are relative to its materialProperties entry."""

    index: int
    # (path, reason, detail, original value, converted value)
    losses: list[tuple[str, str, str, Any, Any]] = field(default_factory=list)
    # (path, reason, detail, original value)
    unknown: list[tuple[str, str, str, Any]] = field(default_factory=list)
    shade_texture_filled: bool = False


@dataclass
class MigrationResult:
    migrated: list[MaterialMigration] = field(default_factory=list)
    extensions_used: list[str] = field(default_factory=list)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _round(value: float) -> float:
    rounded = round(float(value), 6)
    return 0.0 if rounded == 0.0 else rounded


def _clamp(value: float, low: float, high: float) -> float:
    return min(max(value, low), high)


def srgb_to_linear(value: float) -> float:
    """IEC 61966-2-1 transfer function; values above 1 use Unity's power curve."""
    if value <= 0.04045:
        return value / 12.92
    if value < 1.0:
        return ((value + 0.055) / 1.055) ** 2.4
    return value**2.2


def is_migratable(entry: Any) -> bool:
    """True for a VRM/MToon entry that really stores settings."""
    return (
        isinstance(entry, Mapping)
        and entry.get("shader") == MTOON_V0_SHADER
        and any(isinstance(entry.get(block), Mapping) and entry[block] for block in _BLOCKS)
    )


class _Source:
    """Typed access to one materialProperties entry; notes whatever cannot be read."""

    def __init__(self, entry: Mapping[str, Any], out: MaterialMigration, texture_count: int) -> None:
        self.entry = entry
        self.out = out
        self.blocks: dict[str, Mapping[str, Any]] = {}
        for name in _BLOCKS:
            block = entry.get(name)
            if isinstance(block, Mapping):
                self.blocks[name] = block
            else:
                self.blocks[name] = {}
                if block is not None:
                    self._unknown(name, "invalid_mtoon_property", "Expected a JSON object.", block)
        self.textures: dict[str, int] = {}
        for key, value in self.blocks["textureProperties"].items():
            if key in _KNOWN_TEXTURES or key in _LOST_TEXTURES:
                if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < texture_count:
                    self.textures[key] = value
                else:
                    self._unknown(
                        f"textureProperties.{key}",
                        "invalid_mtoon_property",
                        "The texture index does not exist.",
                        value,
                    )

    def _unknown(self, path: str, reason: str, detail: str, value: Any) -> None:
        self.out.unknown.append((path, reason, detail, value))

    def number(self, key: str) -> float:
        value = self.blocks["floatProperties"].get(key)
        if value is None:
            return _FLOAT_DEFAULTS[key]
        if _is_number(value):
            return float(value)
        self._unknown(f"floatProperties.{key}", "invalid_mtoon_property", "Expected a number.", value)
        return _FLOAT_DEFAULTS[key]

    def mode(self, key: str, count: int) -> int:
        value = int(self.number(key))
        if 0 <= value < count:
            return value
        self._unknown(
            f"floatProperties.{key}",
            "invalid_mtoon_property",
            f"Expected 0 to {count - 1}.",
            self.blocks["floatProperties"].get(key),
        )
        return int(_FLOAT_DEFAULTS[key])

    def color(self, key: str) -> list[float]:
        value = self.blocks["vectorProperties"].get(key)
        if value is None:
            return list(_COLOR_DEFAULTS[key])
        if isinstance(value, list) and len(value) in (3, 4) and all(_is_number(v) for v in value):
            return [float(v) for v in value] + [1.0] * (4 - len(value))
        self._unknown(f"vectorProperties.{key}", "invalid_mtoon_property", "Expected a color.", value)
        return list(_COLOR_DEFAULTS[key])

    def linear_rgb(self, key: str) -> list[float]:
        color = self.color(key)[:3]
        linear = [_round(_clamp(srgb_to_linear(c), 0.0, 1.0)) for c in color]
        if any(not 0.0 <= c <= 1.0 for c in color):
            self.out.losses.append(
                (
                    f"vectorProperties.{key}",
                    "vrm1_color_range",
                    "VRM 1.0 MToon colors stay within 0 to 1; brighter values are cut off.",
                    self.blocks["vectorProperties"].get(key),
                    linear,
                )
            )
        return linear

    def main_texture_transform(self) -> dict[str, list[float]] | None:
        value = self.blocks["vectorProperties"].get("_MainTex")
        if value is None:
            return None
        if not (isinstance(value, list) and len(value) == 4 and all(_is_number(v) for v in value)):
            self._unknown(
                "vectorProperties._MainTex", "invalid_mtoon_property", "Expected 4 numbers.", value
            )
            return None
        offset_x, offset_y, scale_x, scale_y = (float(v) for v in value)
        if (offset_x, offset_y, scale_x, scale_y) == (0.0, 0.0, 1.0, 1.0):
            return None
        return {
            "offset": [_round(offset_x), _round(1.0 - offset_y - scale_y)],
            "scale": [_round(scale_x), _round(scale_y)],
        }


def _render_mode(entry: Mapping[str, Any]) -> int:
    block = entry.get("floatProperties")
    value = block.get("_BlendMode") if isinstance(block, Mapping) else None
    return int(value) if _is_number(value) and 0 <= int(value) < len(_RENDER_MODES) else 0


def _render_queue(entry: Mapping[str, Any], mode: int) -> int:
    queue = entry.get("renderQueue")
    if isinstance(queue, int) and not isinstance(queue, bool) and queue >= 0:
        return queue
    return _DEFAULT_QUEUES.get(mode, 2000)


def _queue_offsets(entries: Sequence[Any]) -> dict[int, dict[int, int]]:
    """Map 0.x render queues to 1.0 offsets, keeping the draw order of each group.

    VRM 1.0 allows -9..0 for transparent materials and 0..9 with Z-write.
    """
    queues: dict[int, set[int]] = {_TRANSPARENT: set(), _TRANSPARENT_WITH_Z_WRITE: set()}
    for entry in entries:
        if is_migratable(entry):
            mode = _render_mode(entry)
            if mode in queues:
                queues[mode].add(_render_queue(entry, mode))
    return {
        _TRANSPARENT: {q: -i for i, q in enumerate(sorted(queues[_TRANSPARENT], reverse=True))},
        _TRANSPARENT_WITH_Z_WRITE: {
            q: i for i, q in enumerate(sorted(queues[_TRANSPARENT_WITH_Z_WRITE]))
        },
    }


def _shading_range(toony: float, shift: float) -> tuple[float, float]:
    """Return VRM 1.0 ``(shadingToonyFactor, shadingShiftFactor)``."""
    low, high = shift, 1.0 + (shift - 1.0) * _clamp(toony, 0.0, 1.0)
    return (
        _round(_clamp((2.0 - (high - low)) * 0.5, 0.0, 1.0)),
        _round(_clamp(-(high + low) * 0.5, -1.0, 1.0)),
    )


def _migrate_material(
    material: dict[str, Any],
    entry: Mapping[str, Any],
    out: MaterialMigration,
    texture_count: int,
    queue_offsets: Mapping[int, Mapping[int, int]],
) -> None:
    src = _Source(entry, out, texture_count)
    transform = src.main_texture_transform()

    def texture(key: str, previous: Any = None, *, transformed: bool = True) -> dict[str, Any]:
        index = src.textures[key]
        same = isinstance(previous, Mapping) and previous.get("index") == index
        info = copy.deepcopy(dict(previous)) if same else {"index": index}
        extensions = dict(info.pop("extensions", None) or {})
        extensions.pop(TEXTURE_TRANSFORM_EXTENSION_NAME, None)
        if transformed and transform is not None:
            extensions[TEXTURE_TRANSFORM_EXTENSION_NAME] = copy.deepcopy(transform)
        if extensions:
            info["extensions"] = extensions
        return info

    mtoon: dict[str, Any] = {"specVersion": "1.0"}

    # Rendering
    mode = src.mode("_BlendMode", len(_RENDER_MODES))
    material["alphaMode"] = _RENDER_MODES[mode]
    if material["alphaMode"] == "MASK":
        material["alphaCutoff"] = _round(max(src.number("_Cutoff"), 0.0))
    mtoon["transparentWithZWrite"] = mode == _TRANSPARENT_WITH_Z_WRITE
    offset = queue_offsets.get(mode, {}).get(_render_queue(entry, mode), 0)
    limited = int(_clamp(offset, -_MAX_QUEUE_OFFSET, _MAX_QUEUE_OFFSET))
    mtoon["renderQueueOffsetNumber"] = limited
    if limited != offset:
        out.losses.append(
            (
                "renderQueue",
                "vrm1_render_queue_range",
                "VRM 1.0 allows 10 draw order steps; materials beyond that share the last one.",
                entry.get("renderQueue"),
                limited,
            )
        )
    cull = src.mode("_CullMode", 3)
    material["doubleSided"] = cull != 2
    if cull == 1:
        out.losses.append(
            (
                "floatProperties._CullMode",
                "vrm1_no_front_face_culling",
                "glTF cannot hide front faces only; the material is drawn on both sides.",
                src.blocks["floatProperties"].get("_CullMode"),
                "doubleSided=true",
            )
        )

    # Lit and shade colors
    pbr = material.get("pbrMetallicRoughness")
    if not isinstance(pbr, dict):
        pbr = material["pbrMetallicRoughness"] = {"metallicFactor": 0.0, "roughnessFactor": 0.9}
    alpha = _round(_clamp(src.color("_Color")[3], 0.0, 1.0))
    pbr["baseColorFactor"] = [*src.linear_rgb("_Color"), alpha]
    mtoon["shadeColorFactor"] = src.linear_rgb("_ShadeColor")
    if "_MainTex" in src.textures:
        pbr["baseColorTexture"] = texture("_MainTex", pbr.get("baseColorTexture"))
    if "_ShadeTexture" in src.textures:
        mtoon["shadeMultiplyTexture"] = texture("_ShadeTexture")
    elif "_MainTex" in src.textures:
        # Same choice as UniVRM: many 0.x avatars omit the shade texture because
        # the 0.x shader still looked acceptable, but in 1.0 shadows would lose
        # the picture and turn into flat color.
        mtoon["shadeMultiplyTexture"] = texture("_MainTex")
        out.shade_texture_filled = True
    if "_BumpMap" in src.textures:
        material["normalTexture"] = {
            **texture("_BumpMap", material.get("normalTexture")),
            "scale": _round(src.number("_BumpScale")),
        }

    # Lighting
    mtoon["shadingToonyFactor"], mtoon["shadingShiftFactor"] = _shading_range(
        src.number("_ShadeToony"), src.number("_ShadeShift")
    )
    mtoon["giEqualizationFactor"] = _round(
        _clamp(1.0 - src.number("_IndirectLightIntensity"), 0.0, 1.0)
    )

    # Emission (stored as linear, may exceed 1)
    emission = [max(c, 0.0) for c in src.color("_EmissionColor")[:3]]
    strength = max(1.0, *emission)
    material["emissiveFactor"] = [_round(c / strength) for c in emission]
    extensions = material.get("extensions")
    if not isinstance(extensions, dict):
        extensions = material["extensions"] = {}
    extensions.pop(EMISSIVE_STRENGTH_EXTENSION_NAME, None)
    if strength > 1.0:
        extensions[EMISSIVE_STRENGTH_EXTENSION_NAME] = {"emissiveStrength": _round(strength)}
    if "_EmissionMap" in src.textures:
        material["emissiveTexture"] = texture("_EmissionMap", material.get("emissiveTexture"))

    # Rim light and MatCap
    rim = src.linear_rgb("_RimColor")
    mtoon["parametricRimColorFactor"] = rim
    mtoon["parametricRimFresnelPowerFactor"] = _round(max(src.number("_RimFresnelPower"), 0.0))
    mtoon["parametricRimLiftFactor"] = _round(src.number("_RimLift"))
    if "_SphereAdd" in src.textures:
        mtoon["matcapTexture"] = texture("_SphereAdd", transformed=False)
        mtoon["matcapFactor"] = [1.0, 1.0, 1.0]
    else:
        mtoon["matcapFactor"] = [0.0, 0.0, 0.0]
    if "_RimTexture" in src.textures:
        mtoon["rimMultiplyTexture"] = texture("_RimTexture")
    mtoon["rimLightingMixFactor"] = 1.0
    rim_mix = src.blocks["floatProperties"].get("_RimLightingMix")
    if rim_mix is not None and rim_mix != 1 and (any(rim) or "_SphereAdd" in src.textures):
        out.losses.append(
            (
                "floatProperties._RimLightingMix",
                "vrm1_rim_and_matcap_share_lighting_mix",
                "VRM 1.0 applies one lighting mix to rim light and MatCap; it is set to 1 as UniVRM does.",
                rim_mix,
                1.0,
            )
        )

    # Outline
    width_mode = src.mode("_OutlineWidthMode", 3)
    width = max(src.number("_OutlineWidth"), 0.0)
    mtoon["outlineWidthMode"] = ("none", "worldCoordinates", "screenCoordinates")[width_mode]
    mtoon["outlineWidthFactor"] = _round((0.0, width * 0.01, width * 0.005)[width_mode])
    if "_OutlineWidthTexture" in src.textures:
        mtoon["outlineWidthMultiplyTexture"] = texture("_OutlineWidthTexture")
    mtoon["outlineColorFactor"] = src.linear_rgb("_OutlineColor")
    mtoon["outlineLightingMixFactor"] = (
        _round(_clamp(src.number("_OutlineLightingMix"), 0.0, 1.0))
        if src.mode("_OutlineColorMode", 2) == 1
        else 0.0
    )
    max_distance = src.blocks["floatProperties"].get("_OutlineScaledMaxDistance")
    if width_mode == 2 and max_distance is not None and max_distance != 1:
        out.losses.append(
            (
                "floatProperties._OutlineScaledMaxDistance",
                "vrm1_no_outline_max_distance",
                "VRM 1.0 MToon has no distance limit for screen-space outlines.",
                max_distance,
                None,
            )
        )

    # UV animation
    if "_UvAnimMaskTexture" in src.textures:
        mtoon["uvAnimationMaskTexture"] = texture("_UvAnimMaskTexture")
    mtoon["uvAnimationScrollXSpeedFactor"] = _round(src.number("_UvAnimScrollX"))
    mtoon["uvAnimationScrollYSpeedFactor"] = _round(-src.number("_UvAnimScrollY"))
    mtoon["uvAnimationRotationSpeedFactor"] = _round(src.number("_UvAnimRotation") * math.tau)

    extensions.setdefault(UNLIT_EXTENSION_NAME, {})  # Fallback for apps without MToon.
    extensions[MTOON_EXTENSION_NAME] = mtoon
    _note_leftovers(entry, src, out)


def _note_leftovers(entry: Mapping[str, Any], src: _Source, out: MaterialMigration) -> None:
    """Record every value that the conversion above did not use."""
    for key, value in src.blocks["floatProperties"].items():
        if key in _LOST_FLOATS:
            neutral, detail = _LOST_FLOATS[key]
            if value != neutral:
                out.losses.append((f"floatProperties.{key}", "no_vrm1_mtoon_equivalent", detail, value, None))
        elif not (
            key in _FLOAT_DEFAULTS
            or key in _DERIVED_FLOATS
            or key in ("_RimLightingMix", "_OutlineScaledMaxDistance")
        ):
            out.unknown.append(
                (f"floatProperties.{key}", "unmapped_mtoon_property", "Not an MToon 0.x property.", value)
            )
    for key, value in src.blocks["vectorProperties"].items():
        if key in _COLOR_DEFAULTS or key == "_MainTex":
            continue
        if key in _KNOWN_TEXTURES or key in _LOST_TEXTURES:
            if value != [0, 0, 1, 1]:
                out.losses.append(
                    (
                        f"vectorProperties.{key}",
                        "mtoon0_uses_main_texture_transform_only",
                        "MToon 0.x ignores this value and places every texture like _MainTex.",
                        value,
                        None,
                    )
                )
        else:
            out.unknown.append(
                (f"vectorProperties.{key}", "unmapped_mtoon_property", "Not an MToon 0.x property.", value)
            )
    for key, value in src.blocks["textureProperties"].items():
        if key in src.textures and key in _LOST_TEXTURES:
            out.losses.append(
                (f"textureProperties.{key}", "no_vrm1_mtoon_equivalent", _LOST_TEXTURES[key], value, None)
            )
        elif key not in _KNOWN_TEXTURES and key not in _LOST_TEXTURES:
            out.unknown.append(
                (f"textureProperties.{key}", "unmapped_mtoon_property", "Not an MToon 0.x property.", value)
            )
    # name repeats the glTF material; keywords and tags follow from the values above.
    handled = {"name", "shader", "renderQueue", "keywordMap", "tagMap", *_BLOCKS}
    for key, value in entry.items():
        if key not in handled:
            out.unknown.append((key, "unmapped_mtoon_property", "Not a materialProperties field.", value))


def _uses_texture_transform(material: Mapping[str, Any]) -> bool:
    def found(value: Any) -> bool:
        if isinstance(value, Mapping):
            return TEXTURE_TRANSFORM_EXTENSION_NAME in value or any(found(v) for v in value.values())
        return False

    return found(material)


def migrate_mtoon_materials(gltf: dict[str, Any], entries: Any) -> MigrationResult:
    """Write ``VRMC_materials_mtoon`` into ``gltf["materials"]`` in place.

    ``entries`` is ``VRM.materialProperties``. Entries of other shaders, and
    MToon entries without any stored setting, are left to the caller.
    """
    result = MigrationResult()
    materials = gltf.get("materials")
    if not isinstance(entries, list) or not isinstance(materials, list):
        return result
    texture_count = len(gltf.get("textures") or [])
    offsets = _queue_offsets(entries[: len(materials)])
    used: set[str] = set()
    for index, (material, entry) in enumerate(zip(materials, entries)):
        if not is_migratable(entry):
            continue
        extensions = material.get("extensions")
        if isinstance(extensions, Mapping) and MTOON_EXTENSION_NAME in extensions:
            continue
        out = MaterialMigration(index)
        _migrate_material(material, entry, out, texture_count, offsets)
        result.migrated.append(out)
        used.update(material["extensions"])
        if _uses_texture_transform(material):
            used.add(TEXTURE_TRANSFORM_EXTENSION_NAME)
    result.extensions_used = sorted(used)
    return result
