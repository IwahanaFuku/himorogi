"""Rule-driven material parameter conversion engine for vrm-convert.

Loads human-readable JSON mapping tables (e.g. ``rules/liltoon_to_mtoon.json``)
and converts material parameter dictionaries without mutating inputs or raising
runtime exceptions during conversion.

Uses the Python standard library only and performs no network access.
"""

from __future__ import annotations

import copy
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SUPPORTED_SCHEMA_VERSIONS = frozenset({1})
VALID_TRANSFORMS = frozenset({"copy", "numeric", "color", "map", "drop"})

_NUMERIC_ALLOWED_PARAMS = frozenset({"scale", "offset", "min", "max", "round_digits"})
_COLOR_ALLOWED_PARAMS = frozenset(
    {"output_channels", "default_alpha", "srgb_to_linear", "clamp"}
)
_MAP_ALLOWED_PARAMS = frozenset({"mapping", "default"})
_HEX_COLOR_RE = re.compile(r"^#([0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")


class RuleLoadError(ValueError):
    """Raised when a rule table JSON file cannot be loaded or fails validation."""


@dataclass(frozen=True)
class PropertyRule:
    """Single source-to-target parameter conversion rule."""

    source: str
    target: str | None
    transform: str
    params: dict[str, Any] = field(default_factory=dict)
    reason: str | None = None
    note: str | None = None


@dataclass(frozen=True)
class ShaderVariant:
    """Declared generated shader variant matched by a ``RuleSet``."""

    shader: str
    dropped_properties: dict[str, PropertyRule] = field(default_factory=dict)
    description: str | None = None


@dataclass(frozen=True)
class RuleSet:
    """Validated collection of parameter conversion rules for a shader pair."""

    source_shader: str
    target_shader: str
    rules: dict[str, PropertyRule]
    schema_version: int = 1
    target_spec: str | None = None
    description: str | None = None
    source_shader_variants: tuple[ShaderVariant, ...] = ()

    @property
    def matched_shaders(self) -> tuple[str, ...]:
        """All canonical shader names matched by this rule set."""
        return (self.source_shader, *(v.shader for v in self.source_shader_variants))

    def match_variant(self, shader: str | None) -> ShaderVariant | None:
        """Return the matching ``ShaderVariant`` for ``shader``, or ``None``."""
        if not isinstance(shader, str):
            return None
        norm = shader.strip().lower()
        if not norm:
            return None
        for variant in self.source_shader_variants:
            if variant.shader.strip().lower() == norm:
                return variant
        return None

    def matches_shader(self, shader: str | None) -> bool:
        """Return True if ``shader`` matches ``source_shader`` or a declared variant."""
        if not isinstance(shader, str):
            return False
        norm = shader.strip().lower()
        if not norm:
            return False
        if norm == self.source_shader.strip().lower():
            return True
        return self.match_variant(norm) is not None

    def get_rule_for_shader(
        self,
        source_property: str,
        shader: str | None = None,
    ) -> PropertyRule | None:
        """Return the rule for ``source_property``, including variant drop rules."""
        base_rule = self.rules.get(source_property)
        if base_rule is not None:
            return base_rule
        variant = self.match_variant(shader)
        if variant is not None:
            return variant.dropped_properties.get(source_property)
        return None


@dataclass(frozen=True)
class UnmappedItem:
    """An input parameter that could not be mapped to the target shader."""

    source: str
    value: Any
    reason: str = "not_in_rules"

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "value": self.value,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class TransformedItem:
    """Record of a value modification or explicit drop performed during conversion."""

    source: str
    target: str | None
    transform: str
    before: Any
    after: Any
    detail: str
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "source": self.source,
            "target": self.target,
            "transform": self.transform,
            "before": self.before,
            "after": self.after,
            "detail": self.detail,
        }
        if self.reason is not None:
            data["reason"] = self.reason
        return data


@dataclass
class ConversionResult:
    """Structured output of converting one material's parameters."""

    converted: dict[str, Any]
    unmapped: list[UnmappedItem] = field(default_factory=list)
    transformed: list[TransformedItem] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def dropped(self) -> list[TransformedItem]:
        """Convenience view of explicitly dropped parameters."""
        return [item for item in self.transformed if item.transform == "drop"]

    def to_dict(self) -> dict[str, Any]:
        return {
            "converted": self.converted,
            "unmapped": [item.to_dict() for item in self.unmapped],
            "transformed": [item.to_dict() for item in self.transformed],
            "warnings": list(self.warnings),
        }


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _is_non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and len(value.strip()) > 0


def _safe_deepcopy(value: Any) -> Any:
    try:
        return copy.deepcopy(value)
    except Exception:
        return value


def _normalize_shader_slug(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")
    if not slug:
        raise ValueError(f"Invalid shader name: {name!r}")
    return slug


def resolve_rules_path(
    source_shader: str,
    target_shader: str = "MToon",
    rules_dir: str | Path | None = None,
) -> Path:
    """Return the canonical rule file path for a shader pair under ``rules/``.

    Example: ``resolve_rules_path("lilToon", "MToon")`` resolves to
    ``<rules_dir>/liltoon_to_mtoon.json``.
    """
    base_dir = (
        Path(rules_dir)
        if rules_dir is not None
        else Path(__file__).resolve().parent / "rules"
    )
    src_slug = _normalize_shader_slug(source_shader)
    dst_slug = _normalize_shader_slug(target_shader)
    return base_dir / f"{src_slug}_to_{dst_slug}.json"


def _validate_rule_params(
    transform: str,
    params: Any,
    *,
    prefix: str,
) -> dict[str, Any]:
    if params is None:
        raw_params: dict[str, Any] = {}
    elif isinstance(params, dict):
        raw_params = copy.deepcopy(params)
    else:
        raise RuleLoadError(f"{prefix}: 'params' must be an object.")

    if transform == "copy":
        if raw_params:
            raise RuleLoadError(
                f"{prefix}: transform 'copy' does not accept params: {sorted(raw_params)}."
            )
        return {}

    if transform == "drop":
        if raw_params:
            raise RuleLoadError(
                f"{prefix}: transform 'drop' does not accept params: {sorted(raw_params)}."
            )
        return {}

    if transform == "numeric":
        unknown = set(raw_params) - _NUMERIC_ALLOWED_PARAMS
        if unknown:
            raise RuleLoadError(
                f"{prefix}: unknown numeric params: {sorted(unknown)}."
            )
        for key in ("scale", "offset", "min", "max"):
            if key in raw_params and raw_params[key] is not None:
                if not _is_finite_number(raw_params[key]):
                    raise RuleLoadError(
                        f"{prefix}: numeric param '{key}' must be a finite number."
                    )
        min_v = raw_params.get("min")
        max_v = raw_params.get("max")
        if min_v is not None and max_v is not None and min_v > max_v:
            raise RuleLoadError(
                f"{prefix}: numeric param 'min' ({min_v}) must be <= 'max' ({max_v})."
            )
        if "round_digits" in raw_params and raw_params["round_digits"] is not None:
            rd = raw_params["round_digits"]
            if not isinstance(rd, int) or isinstance(rd, bool) or rd < 0:
                raise RuleLoadError(
                    f"{prefix}: numeric param 'round_digits' must be a non-negative integer."
                )
        return raw_params

    if transform == "color":
        unknown = set(raw_params) - _COLOR_ALLOWED_PARAMS
        if unknown:
            raise RuleLoadError(
                f"{prefix}: unknown color params: {sorted(unknown)}."
            )
        if "output_channels" in raw_params and raw_params["output_channels"] is not None:
            oc = raw_params["output_channels"]
            if isinstance(oc, bool) or oc not in (3, 4):
                raise RuleLoadError(
                    f"{prefix}: color param 'output_channels' must be 3 or 4."
                )
        if "default_alpha" in raw_params and raw_params["default_alpha"] is not None:
            if not _is_finite_number(raw_params["default_alpha"]):
                raise RuleLoadError(
                    f"{prefix}: color param 'default_alpha' must be a finite number."
                )
        if "srgb_to_linear" in raw_params:
            if not isinstance(raw_params["srgb_to_linear"], bool):
                raise RuleLoadError(
                    f"{prefix}: color param 'srgb_to_linear' must be a boolean."
                )
        if "clamp" in raw_params and raw_params["clamp"] is not None:
            clamp = raw_params["clamp"]
            if (
                not isinstance(clamp, list)
                or len(clamp) != 2
                or not _is_finite_number(clamp[0])
                or not _is_finite_number(clamp[1])
                or clamp[0] > clamp[1]
            ):
                raise RuleLoadError(
                    f"{prefix}: color param 'clamp' must be [min, max] with min <= max."
                )
        return raw_params

    if transform == "map":
        unknown = set(raw_params) - _MAP_ALLOWED_PARAMS
        if unknown:
            raise RuleLoadError(
                f"{prefix}: unknown map params: {sorted(unknown)}."
            )
        if "mapping" not in raw_params or not isinstance(raw_params["mapping"], dict):
            raise RuleLoadError(
                f"{prefix}: transform 'map' requires a 'mapping' object in params."
            )
        return raw_params

    raise RuleLoadError(f"{prefix}: unsupported transform {transform!r}.")


def parse_rules(data: Any, *, source_name: str = "<memory>") -> RuleSet:
    """Validate and construct a ``RuleSet`` from a decoded JSON object.

    Raises ``RuleLoadError`` if the schema or any rule entry is malformed.
    """
    if not isinstance(data, dict):
        raise RuleLoadError(f"{source_name}: root JSON value must be an object.")

    schema_version = data.get("schema_version", 1)
    if (
        isinstance(schema_version, bool)
        or not isinstance(schema_version, int)
        or schema_version not in SUPPORTED_SCHEMA_VERSIONS
    ):
        raise RuleLoadError(
            f"{source_name}: unsupported 'schema_version': {schema_version!r}."
        )

    source_shader = data.get("source_shader")
    if not _is_non_empty_str(source_shader):
        raise RuleLoadError(
            f"{source_name}: 'source_shader' must be a non-empty string."
        )

    target_shader = data.get("target_shader")
    if not _is_non_empty_str(target_shader):
        raise RuleLoadError(
            f"{source_name}: 'target_shader' must be a non-empty string."
        )

    raw_rules = data.get("rules")
    if not isinstance(raw_rules, list):
        raise RuleLoadError(f"{source_name}: 'rules' must be a list.")

    target_spec = data.get("target_spec")
    if target_spec is not None and not isinstance(target_spec, str):
        raise RuleLoadError(f"{source_name}: 'target_spec' must be a string if set.")

    description = data.get("description")
    if description is not None and not isinstance(description, str):
        raise RuleLoadError(f"{source_name}: 'description' must be a string if set.")

    parsed: dict[str, PropertyRule] = {}
    for idx, entry in enumerate(raw_rules):
        prefix = f"{source_name}: rules[{idx}]"
        if not isinstance(entry, dict):
            raise RuleLoadError(f"{prefix}: rule entry must be an object.")

        source = entry.get("source")
        if not _is_non_empty_str(source):
            raise RuleLoadError(f"{prefix}: 'source' must be a non-empty string.")
        if source in parsed:
            raise RuleLoadError(
                f"{prefix}: duplicate rule for source property {source!r}."
            )

        transform = entry.get("transform")
        if not isinstance(transform, str) or transform not in VALID_TRANSFORMS:
            raise RuleLoadError(
                f"{prefix}: 'transform' must be one of {sorted(VALID_TRANSFORMS)}, "
                f"got {transform!r}."
            )

        target = entry.get("target")
        reason = entry.get("reason")
        note = entry.get("note")

        if note is not None and not isinstance(note, str):
            raise RuleLoadError(f"{prefix}: 'note' must be a string if set.")

        if transform == "drop":
            if target is not None:
                raise RuleLoadError(
                    f"{prefix}: transform 'drop' must not specify a non-null 'target'."
                )
            if not _is_non_empty_str(reason):
                raise RuleLoadError(
                    f"{prefix}: transform 'drop' requires a non-empty 'reason'."
                )
        else:
            if not _is_non_empty_str(target):
                raise RuleLoadError(
                    f"{prefix}: transform {transform!r} requires a non-empty 'target'."
                )
            if reason is not None and not isinstance(reason, str):
                raise RuleLoadError(f"{prefix}: 'reason' must be a string if set.")

        params = _validate_rule_params(
            transform,
            entry.get("params"),
            prefix=prefix,
        )

        parsed[source] = PropertyRule(
            source=source,
            target=target,
            transform=transform,
            params=params,
            reason=reason,
            note=note,
        )

    raw_variants = data.get("source_shader_variants")
    parsed_variants: list[ShaderVariant] = []
    if raw_variants is not None:
        if not isinstance(raw_variants, list):
            raise RuleLoadError(
                f"{source_name}: 'source_shader_variants' must be a list if set."
            )
        seen_shaders: set[str] = {source_shader.strip().lower()}
        for v_idx, v_entry in enumerate(raw_variants):
            v_prefix = f"{source_name}: source_shader_variants[{v_idx}]"
            if not isinstance(v_entry, dict):
                raise RuleLoadError(f"{v_prefix}: variant entry must be an object.")

            v_shader = v_entry.get("shader")
            if not _is_non_empty_str(v_shader):
                raise RuleLoadError(
                    f"{v_prefix}: 'shader' must be a non-empty string."
                )
            v_shader_norm = v_shader.strip().lower()
            if v_shader_norm in seen_shaders:
                raise RuleLoadError(
                    f"{v_prefix}: duplicate source shader variant {v_shader!r}."
                )
            seen_shaders.add(v_shader_norm)

            v_desc = v_entry.get("description")
            if v_desc is not None and not isinstance(v_desc, str):
                raise RuleLoadError(
                    f"{v_prefix}: 'description' must be a string if set."
                )

            raw_dropped = v_entry.get("dropped_properties")
            v_dropped: dict[str, PropertyRule] = {}
            if raw_dropped is not None:
                if not isinstance(raw_dropped, list):
                    raise RuleLoadError(
                        f"{v_prefix}: 'dropped_properties' must be a list if set."
                    )
                for d_idx, d_entry in enumerate(raw_dropped):
                    d_prefix = f"{v_prefix}.dropped_properties[{d_idx}]"
                    if not isinstance(d_entry, dict):
                        raise RuleLoadError(
                            f"{d_prefix}: dropped property entry must be an object."
                        )
                    d_source = d_entry.get("source")
                    if not _is_non_empty_str(d_source):
                        raise RuleLoadError(
                            f"{d_prefix}: 'source' must be a non-empty string."
                        )
                    if d_source in parsed:
                        raise RuleLoadError(
                            f"{d_prefix}: dropped property {d_source!r} conflicts "
                            "with a base rule in 'rules'."
                        )
                    if d_source in v_dropped:
                        raise RuleLoadError(
                            f"{d_prefix}: duplicate dropped property {d_source!r}."
                        )
                    d_reason = d_entry.get("reason")
                    if not _is_non_empty_str(d_reason):
                        raise RuleLoadError(
                            f"{d_prefix}: dropped property requires a non-empty 'reason'."
                        )
                    d_note = d_entry.get("note")
                    if d_note is not None and not isinstance(d_note, str):
                        raise RuleLoadError(
                            f"{d_prefix}: 'note' must be a string if set."
                        )
                    v_dropped[d_source] = PropertyRule(
                        source=d_source,
                        target=None,
                        transform="drop",
                        params={},
                        reason=d_reason,
                        note=d_note,
                    )

            parsed_variants.append(
                ShaderVariant(
                    shader=v_shader.strip(),
                    dropped_properties=v_dropped,
                    description=v_desc,
                )
            )

    return RuleSet(
        source_shader=source_shader,
        target_shader=target_shader,
        rules=parsed,
        schema_version=schema_version,
        target_spec=target_spec,
        description=description,
        source_shader_variants=tuple(parsed_variants),
    )


def load_rules(path: str | Path) -> RuleSet:
    """Load and validate a JSON rule table file from disk.

    Raises ``RuleLoadError`` if the file cannot be read, contains invalid JSON,
    or fails rule table schema validation.
    """
    rule_path = Path(path)
    try:
        raw_text = rule_path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise RuleLoadError(f"Failed to read rule table '{rule_path}': {exc}") from exc

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise RuleLoadError(
            f"Invalid JSON in rule table '{rule_path}' "
            f"(line {exc.lineno}, col {exc.colno}): {exc.msg}"
        ) from exc

    return parse_rules(data, source_name=str(rule_path))


def _srgb_channel_to_linear(value: float) -> float:
    if value <= 0.0:
        return value
    if value <= 0.04045:
        return value / 12.92
    return ((value + 0.055) / 1.055) ** 2.4


def _parse_color(value: Any) -> tuple[list[float], str]:
    """Parse list/tuple, RGBA dict, or #RRGGBB(AA) hex string into float list."""
    if isinstance(value, (list, tuple)):
        if len(value) not in (3, 4):
            raise ValueError(f"expected 3 or 4 color channels, got {len(value)}")
        if not all(_is_finite_number(ch) for ch in value):
            raise ValueError("all color channels must be finite numbers")
        return [float(ch) for ch in value], f"{len(value)}-channel array"

    if isinstance(value, Mapping):
        if not all(k in value for k in ("r", "g", "b")):
            raise ValueError("color dict must contain 'r', 'g', and 'b' keys")
        channels = [value["r"], value["g"], value["b"]]
        if "a" in value:
            channels.append(value["a"])
        if not all(_is_finite_number(ch) for ch in channels):
            raise ValueError("all color dict channels must be finite numbers")
        return [float(ch) for ch in channels], f"{len(channels)}-channel dict"

    if isinstance(value, str):
        match = _HEX_COLOR_RE.match(value.strip())
        if not match:
            raise ValueError("color string must match '#RRGGBB' or '#RRGGBBAA'")
        hex_digits = match.group(1)
        channels = [
            int(hex_digits[i : i + 2], 16) / 255.0
            for i in range(0, len(hex_digits), 2)
        ]
        return channels, f"hex string ({len(channels)} channels)"

    raise ValueError(f"unsupported color value type: {type(value).__name__}")


def _apply_numeric(value: Any, params: Mapping[str, Any]) -> tuple[float, str]:
    if not _is_finite_number(value):
        raise ValueError(f"expected finite number, got {type(value).__name__}")

    result = float(value)
    ops: list[str] = []

    scale = params.get("scale")
    if scale is not None:
        result *= float(scale)
        ops.append(f"scaled by {scale}")

    offset = params.get("offset")
    if offset is not None and offset != 0:
        result += float(offset)
        ops.append(f"offset by {offset:+g}")

    min_v = params.get("min")
    max_v = params.get("max")
    if min_v is not None or max_v is not None:
        clamped = result
        if min_v is not None and clamped < float(min_v):
            clamped = float(min_v)
        if max_v is not None and clamped > float(max_v):
            clamped = float(max_v)
        bound_lo = "-inf" if min_v is None else str(min_v)
        bound_hi = "+inf" if max_v is None else str(max_v)
        if clamped != result:
            ops.append(f"clamped to [{bound_lo}, {bound_hi}]")
        else:
            ops.append(f"validated within [{bound_lo}, {bound_hi}]")
        result = clamped

    round_digits = params.get("round_digits")
    if round_digits is not None:
        result = round(result, round_digits)
        ops.append(f"rounded to {round_digits} digits")

    if not ops:
        ops.append("converted to float")

    return result, "; ".join(ops)


def _apply_color(value: Any, params: Mapping[str, Any]) -> tuple[list[float], str]:
    channels, input_kind = _parse_color(value)
    in_len = len(channels)
    ops: list[str] = []

    if input_kind.startswith("hex") or input_kind.endswith("dict"):
        ops.append(f"normalized from {input_kind}")

    if params.get("srgb_to_linear", False):
        rgb = [_srgb_channel_to_linear(c) for c in channels[:3]]
        channels = rgb + channels[3:]
        ops.append("converted RGB sRGB -> linear")

    target_channels = params.get("output_channels")
    if target_channels == 3 and len(channels) == 4:
        channels = channels[:3]
        ops.append("RGBA -> RGB (dropped alpha)")
    elif target_channels == 4 and len(channels) == 3:
        alpha = float(params.get("default_alpha", 1.0))
        channels = channels + [alpha]
        ops.append(f"RGB -> RGBA (added alpha={alpha})")

    clamp = params.get("clamp")
    if clamp is not None:
        lo, hi = float(clamp[0]), float(clamp[1])
        clamped = [min(max(c, lo), hi) for c in channels]
        if clamped != channels:
            ops.append(f"clamped channels to [{lo}, {hi}]")
        else:
            ops.append(f"validated channels within [{lo}, {hi}]")
        channels = clamped

    if not ops:
        ops.append(f"copied {in_len}-channel color")

    return channels, "; ".join(ops)


def _apply_map(value: Any, params: Mapping[str, Any]) -> tuple[Any, str]:
    mapping = params["mapping"]
    if value in mapping:
        mapped = _safe_deepcopy(mapping[value])
        return mapped, f"mapped {value!r} -> {mapped!r}"

    str_key = str(value)
    if str_key in mapping:
        mapped = _safe_deepcopy(mapping[str_key])
        return mapped, f"mapped {value!r} -> {mapped!r}"

    if "default" in params:
        mapped = _safe_deepcopy(params["default"])
        return mapped, f"value {value!r} not in mapping; used default {mapped!r}"

    raise ValueError(f"value {value!r} not found in mapping table")


def convert_material(material: Any, rules: RuleSet) -> ConversionResult:
    """Convert a single material parameter dictionary using ``rules``.

    Guaranteed not to raise exceptions on runtime material data: unknown
    parameters or values incompatible with a rule are recorded in ``unmapped``
    (never silently discarded), and value modifications / explicit drops are
    recorded in ``transformed``.
    """
    warnings: list[str] = []
    converted: dict[str, Any] = {
        "shader": rules.target_shader,
        "properties": {},
    }
    unmapped: list[UnmappedItem] = []
    transformed: list[TransformedItem] = []

    if not isinstance(material, Mapping):
        warnings.append(
            f"Expected material mapping, got {type(material).__name__}; returned empty result."
        )
        return ConversionResult(
            converted=converted,
            unmapped=unmapped,
            transformed=transformed,
            warnings=warnings,
        )

    if "name" in material and isinstance(material["name"], str):
        converted["name"] = material["name"]

    input_shader = material.get("shader")
    if isinstance(input_shader, str) and input_shader.strip():
        if not rules.matches_shader(input_shader):
            warnings.append(
                f"Input shader {input_shader!r} does not match rule table "
                f"source_shader {rules.source_shader!r}; applied rules anyway."
            )

    raw_properties = material.get("properties")
    if raw_properties is None:
        properties: Mapping[str, Any] = {}
    elif isinstance(raw_properties, Mapping):
        properties = raw_properties
    else:
        warnings.append(
            f"Expected 'properties' mapping, got {type(raw_properties).__name__}; "
            "treated as empty."
        )
        properties = {}

    converted_props: dict[str, Any] = converted["properties"]

    shader_for_lookup = input_shader if isinstance(input_shader, str) else None
    for prop_name, prop_value in properties.items():
        key = str(prop_name)
        orig_copy = _safe_deepcopy(prop_value)
        rule = rules.get_rule_for_shader(key, shader_for_lookup)

        if rule is None:
            unmapped.append(
                UnmappedItem(source=key, value=orig_copy, reason="not_in_rules")
            )
            continue

        if rule.transform == "drop":
            reason = rule.reason or "dropped by rule"
            transformed.append(
                TransformedItem(
                    source=key,
                    target=None,
                    transform="drop",
                    before=orig_copy,
                    after=None,
                    detail=reason,
                    reason=reason,
                )
            )
            continue

        if rule.transform == "copy":
            assert rule.target is not None
            if rule.target in converted_props:
                warnings.append(
                    f"Target property {rule.target!r} overwritten by source {key!r}."
                )
            converted_props[rule.target] = orig_copy
            continue

        try:
            if rule.transform == "numeric":
                new_value, detail = _apply_numeric(orig_copy, rule.params)
            elif rule.transform == "color":
                new_value, detail = _apply_color(orig_copy, rule.params)
            elif rule.transform == "map":
                new_value, detail = _apply_map(orig_copy, rule.params)
            else:
                raise ValueError(f"unsupported transform {rule.transform!r}")
        except Exception as exc:
            err_msg = f"transform_failed ({rule.transform}): {exc}"
            unmapped.append(
                UnmappedItem(source=key, value=orig_copy, reason=err_msg)
            )
            warnings.append(f"Property {key!r}: {err_msg}")
            continue

        assert rule.target is not None
        if rule.target in converted_props:
            warnings.append(
                f"Target property {rule.target!r} overwritten by source {key!r}."
            )
        converted_props[rule.target] = new_value
        transformed.append(
            TransformedItem(
                source=key,
                target=rule.target,
                transform=rule.transform,
                before=orig_copy,
                after=_safe_deepcopy(new_value),
                detail=detail,
            )
        )

    return ConversionResult(
        converted=converted,
        unmapped=unmapped,
        transformed=transformed,
        warnings=warnings,
    )


def convert_materials(materials: Any, rules: RuleSet) -> list[ConversionResult]:
    """Convert a sequence of material dicts using ``rules`` without raising."""
    if not isinstance(materials, Sequence) or isinstance(materials, (str, bytes)):
        return []
    return [convert_material(mat, rules) for mat in materials]


def from_gltf_material(
    gltf_material: Mapping[str, Any],
    *,
    default_shader: str = "",
) -> dict[str, Any]:
    """Adapt a glTF ``materials[]`` element into the engine's input dictionary.

    Texture references remain as index/textureInfo identifiers and no binary
    image data is inspected.
    """
    props: dict[str, Any] = {}
    extras = gltf_material.get("extras")
    shader = default_shader

    if isinstance(extras, Mapping):
        if isinstance(extras.get("shader"), str) and extras["shader"].strip():
            shader = extras["shader"]
        extra_props = extras.get("properties")
        if isinstance(extra_props, Mapping):
            props.update(_safe_deepcopy(dict(extra_props)))

    pbr = gltf_material.get("pbrMetallicRoughness")
    if isinstance(pbr, Mapping):
        if "baseColorFactor" in pbr and "_Color" not in props:
            props["_Color"] = _safe_deepcopy(pbr["baseColorFactor"])
        if "baseColorTexture" in pbr and "_MainTex" not in props:
            props["_MainTex"] = _safe_deepcopy(pbr["baseColorTexture"])

    if "alphaCutoff" in gltf_material and "_Cutoff" not in props:
        props["_Cutoff"] = gltf_material["alphaCutoff"]

    normal_tex = gltf_material.get("normalTexture")
    if isinstance(normal_tex, Mapping):
        if "_BumpMap" not in props:
            props["_BumpMap"] = _safe_deepcopy(normal_tex)
        if "scale" in normal_tex and "_BumpScale" not in props:
            props["_BumpScale"] = normal_tex["scale"]

    if "emissiveTexture" in gltf_material and "_EmissionMap" not in props:
        props["_EmissionMap"] = _safe_deepcopy(gltf_material["emissiveTexture"])
    if "emissiveFactor" in gltf_material and "_EmissionColor" not in props:
        props["_EmissionColor"] = _safe_deepcopy(gltf_material["emissiveFactor"])

    result: dict[str, Any] = {
        "shader": shader,
        "properties": props,
    }
    if isinstance(gltf_material.get("name"), str):
        result["name"] = gltf_material["name"]
    return result