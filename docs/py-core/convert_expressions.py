"""Automatic VRM 1.0 expression preset mapping from glTF morph target names.

Takes a glTF JSON dictionary (dict), matches mesh morph target names against an
external JSON mapping dictionary (e.g. ``rules/expression_presets.json``) with
Japanese and English patterns, ranks candidate presets by confidence
(exact > partial > fuzzy), auto-applies high-confidence mappings to VRM 1.0
``VRMC_vrm.expressions.preset`` without overwriting existing assignments or
mutating the input dict, and returns a structured JSON-serializable report
including applied pairs, low-confidence proposals, unassigned morphs, and
missing presets.

This module does NOT synthesize new morph targets and does NOT support VRM 0.x
BlendShapeMaster. Uses the Python standard library only and performs no network
access.
"""

from __future__ import annotations

import argparse
import copy
import difflib
import json
import math
import re
import sys
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DICTIONARY_SCHEMA_VERSIONS = frozenset({1})
REPORT_SCHEMA_VERSION = 1

DEFAULT_DICTIONARY_PATH = (
    Path(__file__).resolve().parent / "rules" / "expression_presets.json"
)

# Confidence threshold separating automatic application from proposal-only.
# Matching tiers are strictly separated:
#   - exact:   [0.95, 1.00]  -> auto-applied
#   - partial: [0.65, 0.88]  -> auto-applied when >= 0.70, proposal-only below
#   - fuzzy:   [0.40, 0.64]  -> proposal-only (never auto-applied at default 0.70)
DEFAULT_AUTO_APPLY_THRESHOLD = 0.70
DEFAULT_PROPOSAL_THRESHOLD = 0.40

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

_MATCH_TYPE_PRIORITY: dict[str, int] = {
    "exact": 3,
    "partial": 2,
    "fuzzy": 1,
}

_SEPARATOR_RE = re.compile(r"[\s_\-./:()\[\]]+")
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_VRM_BIND_KEYS = ("morphTargetBinds", "materialColorBinds", "textureTransformBinds")


class ExpressionDictionaryError(ValueError):
    """Raised when an expression dictionary JSON file cannot be loaded or validated."""


class ExpressionMappingError(ValueError):
    """Raised when glTF input data, thresholds, or CLI paths fail validation."""


@dataclass(frozen=True)
class PresetRule:
    """Matching rules for a single VRM 1.0 expression preset."""

    preset: str
    category: str
    exact: tuple[str, ...]
    partial: tuple[str, ...]
    partial_tokens: tuple[str, ...]
    exclude_substrings: tuple[str, ...]
    exclude_tokens: tuple[str, ...]
    note: str | None = None
    # ``exact`` words too generic to be trusted inside a longer name (e.g.
    # "default" in "Default hair"): they never score as a partial match.
    exact_only: tuple[str, ...] = ()


@dataclass(frozen=True)
class ExpressionDictionary:
    """Validated collection of morph-to-preset mapping rules."""

    schema_version: int
    target_spec: str
    spec_version: str
    presets: dict[str, PresetRule]
    description: str | None = None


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
class CandidateMatch:
    """Ranked candidate preset match for a morph target name."""

    preset: str
    match_type: str
    confidence: float
    matched_pattern: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "preset": self.preset,
            "match_type": self.match_type,
            "confidence": self.confidence,
            "matched_pattern": self.matched_pattern,
        }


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
    if not nfkc:
        return ()
    split_camel = _CAMEL_BOUNDARY_RE.sub(" ", nfkc)
    raw_tokens = _SEPARATOR_RE.split(split_camel.lower())
    return tuple(tok for tok in raw_tokens if tok)


def _is_ascii_only(text: str) -> bool:
    return all(ord(ch) < 128 for ch in text)


def _contains_subsequence(
    haystack: tuple[str, ...], needle: tuple[str, ...]
) -> bool:
    """Return True if ``needle`` appears contiguously inside ``haystack``."""
    n = len(needle)
    if n == 0 or n > len(haystack):
        return False
    for i in range(len(haystack) - n + 1):
        if haystack[i : i + n] == needle:
            return True
    return False


def resolve_dictionary_path(path: str | Path | None = None) -> Path:
    """Resolve the expression mapping dictionary JSON path."""
    if path is None:
        return DEFAULT_DICTIONARY_PATH
    return Path(path)


def _validate_string_list(
    raw: Any, field_name: str, preset_name: str
) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(
        isinstance(item, str) and item.strip() != "" for item in raw
    ):
        raise ExpressionDictionaryError(
            f"Preset '{preset_name}': '{field_name}' must be a list of non-empty strings."
        )
    return tuple(raw)


def load_expression_dictionary(
    path: str | Path | None = None,
) -> ExpressionDictionary:
    """Load and validate an external JSON expression preset mapping dictionary."""
    dict_path = resolve_dictionary_path(path)
    try:
        raw_text = dict_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ExpressionDictionaryError(
            f"Failed to read expression dictionary '{dict_path}': {exc}"
        ) from exc

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ExpressionDictionaryError(
            f"Invalid JSON in expression dictionary '{dict_path}': {exc}"
        ) from exc

    if not isinstance(data, dict):
        raise ExpressionDictionaryError(
            f"Expression dictionary root must be a JSON object, got {type(data).__name__}."
        )

    schema_version = data.get("schema_version")
    if not _is_valid_int(schema_version) or schema_version not in DICTIONARY_SCHEMA_VERSIONS:
        raise ExpressionDictionaryError(
            f"Unsupported or missing 'schema_version': {schema_version!r} "
            f"(supported: {sorted(DICTIONARY_SCHEMA_VERSIONS)})."
        )

    target_spec = data.get("target_spec", "VRMC_vrm")
    spec_version = data.get("spec_version", "1.0")
    description = data.get("description")
    if not isinstance(target_spec, str) or not target_spec.strip():
        raise ExpressionDictionaryError("'target_spec' must be a non-empty string.")
    if not isinstance(spec_version, str) or not spec_version.strip():
        raise ExpressionDictionaryError("'spec_version' must be a non-empty string.")
    if description is not None and not isinstance(description, str):
        raise ExpressionDictionaryError("'description' must be a string or null.")

    raw_presets = data.get("presets")
    if not isinstance(raw_presets, dict) or not raw_presets:
        raise ExpressionDictionaryError(
            "Expression dictionary must contain a non-empty 'presets' object."
        )

    presets: dict[str, PresetRule] = {}
    for preset_name, spec in raw_presets.items():
        if not isinstance(preset_name, str) or not preset_name.strip():
            raise ExpressionDictionaryError(
                "All preset keys in 'presets' must be non-empty strings."
            )
        if not isinstance(spec, dict):
            raise ExpressionDictionaryError(
                f"Preset '{preset_name}' definition must be a JSON object."
            )
        category = spec.get("category", "custom")
        if not isinstance(category, str) or not category.strip():
            raise ExpressionDictionaryError(
                f"Preset '{preset_name}': 'category' must be a non-empty string."
            )
        note = spec.get("note")
        if note is not None and not isinstance(note, str):
            raise ExpressionDictionaryError(
                f"Preset '{preset_name}': 'note' must be a string or null."
            )

        exact = _validate_string_list(spec.get("exact", []), "exact", preset_name)
        partial = _validate_string_list(
            spec.get("partial", []), "partial", preset_name
        )
        partial_tokens = _validate_string_list(
            spec.get("partial_tokens", []), "partial_tokens", preset_name
        )
        exclude_substrings = _validate_string_list(
            spec.get("exclude_substrings", []), "exclude_substrings", preset_name
        )
        exclude_tokens = _validate_string_list(
            spec.get("exclude_tokens", []), "exclude_tokens", preset_name
        )
        exact_only = _validate_string_list(
            spec.get("exact_only", []), "exact_only", preset_name
        )
        stray = [word for word in exact_only if word not in exact]
        if stray:
            raise ExpressionDictionaryError(
                f"Preset '{preset_name}': 'exact_only' entries must also be listed "
                f"in 'exact': {stray!r}."
            )

        if not exact and not partial and not partial_tokens:
            raise ExpressionDictionaryError(
                f"Preset '{preset_name}' must define at least one pattern in "
                "'exact', 'partial', or 'partial_tokens'."
            )

        presets[preset_name] = PresetRule(
            preset=preset_name,
            category=category,
            exact=exact,
            partial=partial,
            partial_tokens=partial_tokens,
            exclude_substrings=exclude_substrings,
            exclude_tokens=exclude_tokens,
            note=note,
            exact_only=exact_only,
        )

    return ExpressionDictionary(
        schema_version=schema_version,
        target_spec=target_spec,
        spec_version=spec_version,
        presets=presets,
        description=description,
    )


def validate_gltf(gltf: Any) -> None:
    """Validate that ``gltf`` has a valid glTF JSON structure for expression mapping."""
    if not isinstance(gltf, Mapping):
        raise ExpressionMappingError(
            f"glTF root must be a JSON object (dict), got {type(gltf).__name__}."
        )

    if "meshes" not in gltf:
        raise ExpressionMappingError(
            "Invalid glTF input: required top-level key 'meshes' is missing."
        )

    meshes = gltf["meshes"]
    if not isinstance(meshes, list):
        raise ExpressionMappingError(
            f"Invalid glTF input: 'meshes' must be a list, got {type(meshes).__name__}."
        )
    for idx, mesh in enumerate(meshes):
        if not isinstance(mesh, Mapping):
            raise ExpressionMappingError(
                f"Invalid glTF input: meshes[{idx}] must be an object (dict)."
            )
        if "name" in mesh and mesh["name"] is not None and not isinstance(mesh["name"], str):
            raise ExpressionMappingError(
                f"Invalid glTF input: meshes[{idx}].name must be a string."
            )
        extras = mesh.get("extras")
        if extras is not None:
            if not isinstance(extras, Mapping):
                raise ExpressionMappingError(
                    f"Invalid glTF input: meshes[{idx}].extras must be an object."
                )
            if "targetNames" in extras and extras["targetNames"] is not None:
                tn = extras["targetNames"]
                if not isinstance(tn, list) or not all(isinstance(s, str) for s in tn):
                    raise ExpressionMappingError(
                        f"Invalid glTF input: meshes[{idx}].extras.targetNames "
                        "must be a list of strings."
                    )

    if "nodes" in gltf and gltf["nodes"] is not None:
        nodes = gltf["nodes"]
        if not isinstance(nodes, list):
            raise ExpressionMappingError(
                f"Invalid glTF input: 'nodes' must be a list, got {type(nodes).__name__}."
            )
        for idx, node in enumerate(nodes):
            if not isinstance(node, Mapping):
                raise ExpressionMappingError(
                    f"Invalid glTF input: nodes[{idx}] must be an object (dict)."
                )
            if "mesh" in node and node["mesh"] is not None:
                mesh_idx = node["mesh"]
                if not _is_valid_int(mesh_idx) or mesh_idx < 0 or mesh_idx >= len(meshes):
                    raise ExpressionMappingError(
                        f"Invalid glTF input: nodes[{idx}].mesh ({mesh_idx!r}) "
                        f"is out of range for {len(meshes)} mesh(es)."
                    )

    for ext_list_key in ("extensionsUsed", "extensionsRequired"):
        if ext_list_key in gltf and gltf[ext_list_key] is not None:
            ext_list = gltf[ext_list_key]
            if not isinstance(ext_list, list) or not all(
                isinstance(item, str) for item in ext_list
            ):
                raise ExpressionMappingError(
                    f"Invalid glTF input: '{ext_list_key}' must be a list of strings."
                )

    extensions = gltf.get("extensions")
    if extensions is not None:
        if not isinstance(extensions, Mapping):
            raise ExpressionMappingError(
                "Invalid glTF input: 'extensions' must be an object (dict)."
            )
        vrm = extensions.get("VRMC_vrm")
        if vrm is not None:
            if not isinstance(vrm, Mapping):
                raise ExpressionMappingError(
                    "Invalid glTF input: 'extensions.VRMC_vrm' must be an object."
                )
            expressions = vrm.get("expressions")
            if expressions is not None:
                if not isinstance(expressions, Mapping):
                    raise ExpressionMappingError(
                        "Invalid glTF input: 'extensions.VRMC_vrm.expressions' "
                        "must be an object."
                    )
                preset = expressions.get("preset")
                if preset is not None and not isinstance(preset, Mapping):
                    raise ExpressionMappingError(
                        "Invalid glTF input: 'extensions.VRMC_vrm.expressions.preset' "
                        "must be an object."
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


def extract_morph_targets(gltf: Mapping[str, Any]) -> list[MorphTargetRef]:
    """Extract all morph target references from a validated glTF dict.

    Morphs on meshes referenced by glTF nodes are emitted once per referencing
    node with the node's index (required by VRM 1.0 ``morphTargetBinds[].node``).
    Morphs on meshes not referenced by any node are still extracted with
    ``node_index=None`` so they can be honestly reported as unbindable.
    """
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


def _inactive_node_indices(gltf: Mapping[str, Any]) -> set[int]:
    """Return nodes hidden by ``extras.himorogi.activeSelf == false``.

    The Unity avatar description records ``activeSelf`` per node; a node is
    inactive when it or any ancestor is switched off. UniVRM drops morph binds
    on such nodes at export. Files without the flag yield an empty set.
    """
    nodes: list[Any] = list(gltf.get("nodes") or [])
    stack: list[int] = []
    for node_idx, node in enumerate(nodes):
        extras = node.get("extras")
        info = extras.get("himorogi") if isinstance(extras, Mapping) else None
        if isinstance(info, Mapping) and info.get("activeSelf") is False:
            stack.append(node_idx)

    inactive: set[int] = set()
    while stack:
        node_idx = stack.pop()
        if node_idx in inactive:
            continue
        inactive.add(node_idx)
        children = nodes[node_idx].get("children")
        if isinstance(children, list):
            stack.extend(
                c for c in children if _is_valid_int(c) and 0 <= c < len(nodes)
            )
    return inactive


def _is_excluded(
    morph_norm: str,
    morph_kana: str,
    morph_tokens: tuple[str, ...],
    rule: PresetRule,
) -> bool:
    for tok in rule.exclude_tokens:
        if _normalize(tok) in morph_tokens:
            return True
    for sub in rule.exclude_substrings:
        s_norm = _normalize(sub)
        s_kana = _katakana_to_hiragana(s_norm)
        if s_norm in morph_norm or s_kana in morph_kana:
            return True
    return False


def _score_against_rule(
    morph_name: str,
    rule: PresetRule,
    proposal_threshold: float,
) -> CandidateMatch | None:
    """Compute the best CandidateMatch for ``morph_name`` against ``rule``."""
    morph_norm = _normalize(morph_name)
    if not morph_norm:
        return None
    morph_kana = _katakana_to_hiragana(morph_norm)
    morph_compact = _compact(morph_name)
    morph_compact_kana = _katakana_to_hiragana(morph_compact)
    morph_tokens = _tokenize(morph_name)
    morph_tokens_kana = tuple(_katakana_to_hiragana(t) for t in morph_tokens)

    if _is_excluded(morph_norm, morph_kana, morph_tokens, rule):
        return None

    # --- Tier 1: Exact match [0.95, 1.00] ---
    best_exact: tuple[float, int, str] | None = None
    for pat in rule.exact:
        p_norm = _normalize(pat)
        p_kana = _katakana_to_hiragana(p_norm)
        p_compact = _compact(pat)
        p_compact_kana = _katakana_to_hiragana(p_compact)
        score: float | None = None
        if morph_norm == p_norm:
            score = 1.0
        elif morph_kana == p_kana:
            score = 0.98
        elif p_compact and (
            morph_compact == p_compact or morph_compact_kana == p_compact_kana
        ):
            score = 0.95
        if score is not None:
            cand = (score, len(p_compact), pat)
            if best_exact is None or cand > best_exact:
                best_exact = cand

    if best_exact is not None:
        return CandidateMatch(
            preset=rule.preset,
            match_type="exact",
            confidence=round(best_exact[0], 4),
            matched_pattern=best_exact[2],
        )

    # --- Tier 2: Partial match [0.65, 0.88] ---
    best_partial: tuple[float, int, str] | None = None
    morph_len = max(1, len(morph_compact))

    def _consider_partial(score_val: float, pat_len: int, pat_str: str) -> None:
        nonlocal best_partial
        cand = (round(score_val, 4), pat_len, pat_str)
        if best_partial is None or cand > best_partial:
            best_partial = cand

    def _token_score(coverage: float) -> float:
        if coverage >= 0.25:
            return min(0.88, 0.75 + 0.13 * coverage)
        return min(0.6999, 0.66 + 0.16 * coverage)

    for pat in rule.partial_tokens:
        p_norm = _normalize(pat)
        p_kana = _katakana_to_hiragana(p_norm)
        p_compact = _compact(pat)
        if p_norm in morph_tokens or p_kana in morph_tokens_kana:
            coverage = min(1.0, len(p_compact) / morph_len)
            _consider_partial(_token_score(coverage), len(p_compact), pat)

    seen_partial_pats: set[str] = set()
    exact_only = set(rule.exact_only)
    for pat in rule.partial + tuple(p for p in rule.exact if p not in exact_only):
        p_norm = _normalize(pat)
        if p_norm in seen_partial_pats:
            continue
        seen_partial_pats.add(p_norm)
        p_kana = _katakana_to_hiragana(p_norm)
        p_compact = _compact(pat)
        p_tokens = _tokenize(pat)
        p_tokens_kana = tuple(_katakana_to_hiragana(t) for t in p_tokens)
        coverage = min(1.0, len(p_compact) / morph_len)

        if len(p_tokens) >= 2:
            if _contains_subsequence(morph_tokens, p_tokens) or _contains_subsequence(
                morph_tokens_kana, p_tokens_kana
            ):
                _consider_partial(_token_score(coverage), len(p_compact), pat)
            continue

        # Single-token pattern
        ascii_pat = _is_ascii_only(p_norm)
        token_eligible = (ascii_pat and len(p_norm) >= 3) or (
            not ascii_pat and len(p_norm) >= 2
        )
        if token_eligible and (
            p_norm in morph_tokens or p_kana in morph_tokens_kana
        ):
            _consider_partial(_token_score(coverage), len(p_compact), pat)
            continue

        substring_eligible = (ascii_pat and len(p_norm) >= 4) or (
            not ascii_pat and len(p_norm) >= 2
        )
        if substring_eligible and (p_norm in morph_norm or p_kana in morph_kana):
            sub_score = min(0.82, 0.65 + 0.17 * coverage)
            _consider_partial(sub_score, len(p_compact), pat)

    if best_partial is not None and best_partial[0] >= proposal_threshold:
        return CandidateMatch(
            preset=rule.preset,
            match_type="partial",
            confidence=best_partial[0],
            matched_pattern=best_partial[2],
        )

    # --- Tier 3: Fuzzy match [0.40, 0.64] ---
    best_fuzzy: tuple[float, int, str] | None = None

    full_candidates: list[tuple[str, float]] = [(morph_kana, 1.0)]
    if morph_compact_kana != morph_kana:
        full_candidates.append((morph_compact_kana, 1.0))
    for tok in morph_tokens_kana:
        if tok == morph_kana or tok == morph_compact_kana:
            continue
        tok_ascii = _is_ascii_only(tok)
        if (tok_ascii and len(tok) >= 3) or (not tok_ascii and len(tok) >= 2):
            full_candidates.append((tok, 0.95))

    seen_fuzzy_pats: set[str] = set()
    for pat in rule.exact + rule.partial:
        if len(_tokenize(pat)) != 1:
            continue
        p_norm = _normalize(pat)
        if p_norm in seen_fuzzy_pats:
            continue
        seen_fuzzy_pats.add(p_norm)
        p_kana = _katakana_to_hiragana(p_norm)
        p_ascii = _is_ascii_only(p_kana)
        if p_ascii and len(p_kana) < 3:
            continue
        if not p_ascii and len(p_kana) < 2:
            continue
        min_ratio = 0.72 if (p_ascii and len(p_kana) == 3) else 0.65

        for cand_text, damping in full_candidates:
            if _is_ascii_only(cand_text) != p_ascii:
                continue
            if abs(len(cand_text) - len(p_kana)) > max(2, len(p_kana) // 2):
                continue
            ratio = difflib.SequenceMatcher(None, cand_text, p_kana).ratio()
            if ratio < min_ratio:
                continue
            scaled = 0.40 + ((ratio - 0.65) / 0.35) * 0.24
            conf = round(min(0.64, max(0.40, scaled * damping)), 4)
            cand = (conf, len(p_kana), pat)
            if best_fuzzy is None or cand > best_fuzzy:
                best_fuzzy = cand

    if best_fuzzy is not None and best_fuzzy[0] >= proposal_threshold:
        return CandidateMatch(
            preset=rule.preset,
            match_type="fuzzy",
            confidence=best_fuzzy[0],
            matched_pattern=best_fuzzy[2],
        )

    return None


def score_morph_name(
    morph_name: str,
    dictionary: ExpressionDictionary,
    *,
    proposal_threshold: float = DEFAULT_PROPOSAL_THRESHOLD,
) -> list[CandidateMatch]:
    """Rank all candidate presets matching ``morph_name`` by confidence.

    Ordering: confidence descending -> match_type priority (exact > partial > fuzzy)
    -> matched pattern length descending -> preset name ascending.
    """
    candidates: list[CandidateMatch] = []
    for rule in dictionary.presets.values():
        match = _score_against_rule(morph_name, rule, proposal_threshold)
        if match is not None:
            candidates.append(match)

    candidates.sort(
        key=lambda c: (
            -c.confidence,
            -_MATCH_TYPE_PRIORITY[c.match_type],
            -len(c.matched_pattern),
            c.preset,
        )
    )
    return candidates


def _is_preset_already_assigned(preset_obj: Any) -> bool:
    """Return True if a VRM 1.0 preset object already has any active binds."""
    if not isinstance(preset_obj, Mapping):
        return False
    for key in _VRM_BIND_KEYS:
        binds = preset_obj.get(key)
        if isinstance(binds, list) and len(binds) > 0:
            return True
    return False


def _validate_thresholds(
    confidence_threshold: float, proposal_threshold: float
) -> None:
    if not _is_finite_number(confidence_threshold) or not (
        0.0 < float(confidence_threshold) <= 1.0
    ):
        raise ExpressionMappingError(
            f"confidence_threshold must be a finite number in (0.0, 1.0], "
            f"got {confidence_threshold!r}."
        )
    if not _is_finite_number(proposal_threshold) or not (
        0.0 < float(proposal_threshold) <= 1.0
    ):
        raise ExpressionMappingError(
            f"proposal_threshold must be a finite number in (0.0, 1.0], "
            f"got {proposal_threshold!r}."
        )
    if float(proposal_threshold) > float(confidence_threshold):
        raise ExpressionMappingError(
            f"proposal_threshold ({proposal_threshold}) must not exceed "
            f"confidence_threshold ({confidence_threshold})."
        )


def map_expressions(
    gltf: Mapping[str, Any],
    dictionary: ExpressionDictionary | None = None,
    *,
    confidence_threshold: float = DEFAULT_AUTO_APPLY_THRESHOLD,
    proposal_threshold: float = DEFAULT_PROPOSAL_THRESHOLD,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Map morph targets in a glTF JSON dict to VRM 1.0 expression presets.

    Returns ``(new_gltf_dict, report_dict)`` without mutating ``gltf`` and
    without overwriting any already-assigned preset in ``VRMC_vrm.expressions``.
    """
    validate_gltf(gltf)
    _validate_thresholds(confidence_threshold, proposal_threshold)

    active_dict = (
        dictionary if dictionary is not None else load_expression_dictionary()
    )

    result: dict[str, Any] = copy.deepcopy(dict(gltf))

    # Inspect existing VRM 1.0 expression preset assignments.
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
    pre_bound_morph_keys: set[tuple[int, int]] = set()

    for preset_name, preset_obj in existing_preset_map.items():
        if _is_preset_already_assigned(preset_obj):
            preserved_preset_names.add(preset_name)
            morph_binds = preset_obj.get("morphTargetBinds")
            binds_copy: list[dict[str, Any]] = []
            if isinstance(morph_binds, list):
                for bind in morph_binds:
                    if isinstance(bind, Mapping):
                        binds_copy.append(copy.deepcopy(dict(bind)))
                        node_idx = bind.get("node")
                        target_idx = bind.get("index")
                        if _is_valid_int(node_idx) and _is_valid_int(target_idx):
                            pre_bound_morph_keys.add((node_idx, target_idx))
            preserved_presets_report.append(
                {
                    "preset": preset_name,
                    "morph_target_binds": binds_copy,
                }
            )

    morph_refs = extract_morph_targets(result)
    inactive_nodes = _inactive_node_indices(result)

    proposals_report: list[dict[str, Any]] = []
    unassigned_report: list[dict[str, Any]] = []
    contenders: dict[tuple[str, int], list[tuple[MorphTargetRef, list[CandidateMatch]]]] = {}
    pre_assigned_morph_count = 0

    def _record_proposal(
        ref: MorphTargetRef,
        candidates: list[CandidateMatch],
        reason: str,
    ) -> None:
        top = candidates[0]
        proposals_report.append(
            {
                "morph_name": ref.morph_name,
                "node": ref.node_index,
                "node_name": ref.node_name,
                "mesh": ref.mesh_index,
                "mesh_name": ref.mesh_name,
                "index": ref.target_index,
                "reason": reason,
                "recommended_preset": top.preset,
                "match_type": top.match_type,
                "confidence": top.confidence,
                "matched_pattern": top.matched_pattern,
                "candidates": [c.to_dict() for c in candidates],
            }
        )
        unassigned_report.append(
            {
                "morph_name": ref.morph_name,
                "node": ref.node_index,
                "node_name": ref.node_name,
                "mesh": ref.mesh_index,
                "mesh_name": ref.mesh_name,
                "index": ref.target_index,
                "reason": reason,
                "has_proposal": True,
            }
        )

    for ref in morph_refs:
        if (
            ref.node_index is not None
            and (ref.node_index, ref.target_index) in pre_bound_morph_keys
        ):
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
                    "node": ref.node_index,
                    "node_name": ref.node_name,
                    "mesh": ref.mesh_index,
                    "mesh_name": ref.mesh_name,
                    "index": ref.target_index,
                    "reason": "no_match",
                    "has_proposal": False,
                }
            )
            continue

        top = candidates[0]

        if ref.node_index is None:
            _record_proposal(ref, candidates, "no_referencing_node")
            continue

        if top.confidence < confidence_threshold:
            _record_proposal(ref, candidates, "low_confidence")
            continue

        if ref.node_index in inactive_nodes:
            _record_proposal(ref, candidates, "inactive_node")
            continue

        if (
            len(candidates) >= 2
            and top.match_type != "exact"
            and top.match_type == candidates[1].match_type
            and math.isclose(
                top.confidence, candidates[1].confidence, rel_tol=0.0, abs_tol=1e-9
            )
        ):
            _record_proposal(ref, candidates, "ambiguous_candidates")
            continue

        if top.preset in preserved_preset_names:
            _record_proposal(ref, candidates, "preset_already_assigned")
            continue

        contenders.setdefault((top.preset, ref.node_index), []).append(
            (ref, candidates)
        )

    # Resolve conflicts per (preset, node_index): at most one morph per node per preset.
    winners_by_preset: dict[str, list[tuple[MorphTargetRef, list[CandidateMatch]]]] = {}

    for (preset_name, _node_idx), group in sorted(contenders.items()):
        group.sort(
            key=lambda item: (
                -item[1][0].confidence,
                -_MATCH_TYPE_PRIORITY[item[1][0].match_type],
                -len(item[1][0].matched_pattern),
                item[0].target_index,
            )
        )
        winner = group[0]
        winners_by_preset.setdefault(preset_name, []).append(winner)
        for runner_up_ref, runner_up_cands in group[1:]:
            _record_proposal(runner_up_ref, runner_up_cands, "preset_conflict")

    # Apply winning assignments to result glTF under extensions.VRMC_vrm.expressions.preset.
    assignments_report: list[dict[str, Any]] = []
    newly_assigned_presets: set[str] = set()

    if winners_by_preset:
        extensions = result.setdefault("extensions", {})
        vrm = extensions.setdefault("VRMC_vrm", {"specVersion": active_dict.spec_version})
        if "specVersion" not in vrm:
            vrm["specVersion"] = active_dict.spec_version
        expressions = vrm.setdefault("expressions", {})
        preset_map = expressions.setdefault("preset", {})

        ext_used = result.setdefault("extensionsUsed", [])
        if "VRMC_vrm" not in ext_used:
            ext_used.append("VRMC_vrm")

        preset_order = list(active_dict.presets.keys())
        ordered_winning_presets = sorted(
            winners_by_preset.keys(),
            key=lambda name: (
                preset_order.index(name) if name in preset_order else len(preset_order),
                name,
            ),
        )

        for preset_name in ordered_winning_presets:
            node_winners = sorted(
                winners_by_preset[preset_name],
                key=lambda item: (
                    item[0].node_index if item[0].node_index is not None else -1,
                    item[0].target_index,
                ),
            )
            binds: list[dict[str, Any]] = []
            for ref, cands in node_winners:
                top = cands[0]
                binds.append(
                    {
                        "node": ref.node_index,
                        "index": ref.target_index,
                        "weight": 1.0,
                    }
                )
                assignments_report.append(
                    {
                        "preset": preset_name,
                        "morph_name": ref.morph_name,
                        "node": ref.node_index,
                        "node_name": ref.node_name,
                        "mesh": ref.mesh_index,
                        "mesh_name": ref.mesh_name,
                        "index": ref.target_index,
                        "weight": 1.0,
                        "match_type": top.match_type,
                        "confidence": top.confidence,
                        "matched_pattern": top.matched_pattern,
                        "candidates": [c.to_dict() for c in cands],
                    }
                )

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
            newly_assigned_presets.add(preset_name)

    assigned_presets_total = preserved_preset_names | newly_assigned_presets
    missing_presets = [
        preset_name
        for preset_name in active_dict.presets
        if preset_name not in assigned_presets_total
    ]

    # Sort reports deterministically by mesh/node/index.
    def _ref_sort_key(item: Mapping[str, Any]) -> tuple[int, int, int, str]:
        node_val = item["node"] if item["node"] is not None else 10**9
        return (int(item["mesh"]), int(node_val), int(item["index"]), str(item["morph_name"]))

    proposals_report.sort(key=_ref_sort_key)
    unassigned_report.sort(key=_ref_sort_key)

    preserved_known_count = sum(
        1 for p in preserved_preset_names if p in active_dict.presets
    )

    report: dict[str, Any] = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "target_spec": active_dict.target_spec,
        "spec_version": active_dict.spec_version,
        "thresholds": {
            "auto_apply": float(confidence_threshold),
            "proposal": float(proposal_threshold),
        },
        "summary": {
            "total_morphs": len(morph_refs),
            "pre_assigned_morphs": pre_assigned_morph_count,
            "newly_assigned_morphs": len(assignments_report),
            "unassigned_morphs": len(unassigned_report),
            "proposal_count": len(proposals_report),
            "total_presets": len(active_dict.presets),
            "preserved_preset_count": len(preserved_preset_names),
            "preserved_standard_preset_count": preserved_known_count,
            "newly_assigned_preset_count": len(newly_assigned_presets),
            "missing_preset_count": len(missing_presets),
        },
        "assignments": assignments_report,
        "preserved_presets": preserved_presets_report,
        "proposals": proposals_report,
        "unassigned_morphs": unassigned_report,
        "missing_presets": missing_presets,
    }

    return result, report


def _same_path(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return a.absolute() == b.absolute()


def dry_run_expressions_file(
    input_path: str | Path,
    output_path: str | Path,
    report_path: str | Path,
    *,
    dictionary_path: str | Path | None = None,
    confidence_threshold: float = DEFAULT_AUTO_APPLY_THRESHOLD,
    proposal_threshold: float = DEFAULT_PROPOSAL_THRESHOLD,
    indent: int = 2,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run expression preset mapping on a glTF JSON file without modifying input.

    Aborts without writing any output files if validation or loading fails.
    """
    in_path = Path(input_path)
    out_path = Path(output_path)
    rep_path = Path(report_path)

    if _same_path(in_path, out_path):
        raise ExpressionMappingError(
            f"Refusing to overwrite input file: output path '{out_path}' "
            f"resolves to input path '{in_path}'."
        )
    if _same_path(in_path, rep_path):
        raise ExpressionMappingError(
            f"Refusing to overwrite input file: report path '{rep_path}' "
            f"resolves to input path '{in_path}'."
        )
    if _same_path(out_path, rep_path):
        raise ExpressionMappingError(
            f"Output path '{out_path}' and report path '{rep_path}' must be different files."
        )

    if not in_path.is_file():
        raise ExpressionMappingError(f"Input glTF file not found: '{in_path}'.")

    try:
        raw_text = in_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ExpressionMappingError(
            f"Failed to read input glTF file '{in_path}': {exc}"
        ) from exc

    try:
        gltf = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ExpressionMappingError(
            f"Invalid JSON in input glTF file '{in_path}': {exc}"
        ) from exc

    dictionary = load_expression_dictionary(dictionary_path)
    converted_gltf, report = map_expressions(
        gltf,
        dictionary=dictionary,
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
        raise ExpressionMappingError(
            f"Failed to serialize expression mapping output to JSON: {exc}"
        ) from exc

    out_path.parent.mkdir(parents=True, exist_ok=True)
    rep_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(converted_text, encoding="utf-8")
    rep_path.write_text(report_text, encoding="utf-8")

    return converted_gltf, report


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="convert_expressions.py",
        description=(
            "Automatically map glTF morph target names to VRM 1.0 expression "
            "presets using an external JSON dictionary. Writes converted glTF "
            "JSON and a mapping report JSON to separate files without modifying "
            "the input file."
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
            "Path to the expression preset mapping dictionary JSON "
            "(default: rules/expression_presets.json)."
        ),
    )
    parser.add_argument(
        "-o",
        "--output",
        default=None,
        help=(
            "Output path for the converted glTF JSON "
            "(default: <input_dir>/<input_stem>.expressions.json)."
        ),
    )
    parser.add_argument(
        "--report",
        default=None,
        help=(
            "Output path for the mapping report JSON "
            "(default: <input_dir>/<input_stem>.expressions_report.json)."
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
        else in_path.with_name(f"{in_path.stem}.expressions.json")
    )
    rep_path = (
        Path(args.report)
        if args.report is not None
        else in_path.with_name(f"{in_path.stem}.expressions_report.json")
    )

    try:
        _, report = dry_run_expressions_file(
            input_path=in_path,
            output_path=out_path,
            report_path=rep_path,
            dictionary_path=args.dictionary,
            confidence_threshold=args.threshold,
            proposal_threshold=args.proposal_threshold,
            indent=args.indent,
        )
    except (ExpressionMappingError, ExpressionDictionaryError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    s = report["summary"]
    print(
        f"Expression preset mapping complete: "
        f"{s['newly_assigned_preset_count']} preset(s) newly assigned "
        f"({s['preserved_preset_count']} preserved, {s['missing_preset_count']} missing), "
        f"{s['newly_assigned_morphs']}/{s['total_morphs']} morph(s) newly bound "
        f"({s['proposal_count']} proposal(s), {s['unassigned_morphs']} unassigned)."
    )
    print(f"Converted JSON: {out_path}")
    print(f"Mapping report: {rep_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
