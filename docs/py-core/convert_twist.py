"""Automatic virtual twist bone generation for glTF / VRM JSON (prototype).

Synthesizes virtual twist bones along target limb chains (primary target:
forearm, elbow -> wrist; optional generalization: shin, knee -> ankle, or
explicit custom chains) in a glTF 2.0 JSON dictionary without modifying
``convert_rules.py`` or ``convert_apply.py``.

Key guarantees:
- Pure Python standard library only, no network access.
- Non-destructive: returns a new glTF JSON dict (input dict is never mutated),
  leaves untouched vertices, bones, meshes, and materials unchanged, and never
  overwrites input files in CLI/file mode.
- Redistributes target-segment skin weights smoothly by axial position along
  the chain while preserving per-vertex weight normalization (sum == 1.0) and
  glTF 4-influence packing.
- Emits real VRM 1.0 ``VRMC_node_constraint`` Roll constraints by default
  (disableable via ``emit_constraints=False``) and records full roll-drive
  assignments and weight redistribution summaries in a JSON-serializable diff
  report.
- Fails loudly with descriptive ``TwistConversionError`` subclasses on invalid
  input (missing skin/meshes/nodes, missing target chain, zero-length segment,
  external/invalid buffers, etc.).
"""

from __future__ import annotations

import argparse
import base64
import copy
import json
import math
import os
import struct
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import glb_io

REPORT_SCHEMA_VERSION = 1
DEFAULT_TWIST_COUNT = 2
MIN_TWIST_COUNT = 1
MAX_TWIST_COUNT = 3
DEFAULT_CHAINS: tuple[str, ...] = ("forearm",)
DEFAULT_INTERPOLATION = "smoothstep"
SUPPORTED_INTERPOLATIONS = frozenset({"smoothstep", "linear"})

# glTF 2.0 component types
COMPONENT_BYTE = 5120
COMPONENT_UNSIGNED_BYTE = 5121
COMPONENT_SHORT = 5122
COMPONENT_UNSIGNED_SHORT = 5123
COMPONENT_UNSIGNED_INT = 5125
COMPONENT_FLOAT = 5126

_COMPONENT_STRUCT_FMT: dict[int, tuple[str, int]] = {
    COMPONENT_BYTE: ("b", 1),
    COMPONENT_UNSIGNED_BYTE: ("B", 1),
    COMPONENT_SHORT: ("h", 2),
    COMPONENT_UNSIGNED_SHORT: ("H", 2),
    COMPONENT_UNSIGNED_INT: ("I", 4),
    COMPONENT_FLOAT: ("f", 4),
}

_ACCESSOR_TYPE_COUNTS: dict[str, int] = {
    "SCALAR": 1,
    "VEC2": 2,
    "VEC3": 3,
    "VEC4": 4,
    "MAT2": 4,
    "MAT3": 9,
    "MAT4": 16,
}

_SEGMENT_EPSILON = 1e-8
_WEIGHT_EPSILON = 1e-12
_AXIAL_BOUNDARY_EPS = 1e-5
_CARDINAL_ALIGN_THRESHOLD = 0.99

# Named anatomical chain templates:
# (vrm_source_bone, vrm_end_bone, source_name_aliases, end_name_aliases)
_NAMED_CHAIN_TEMPLATES: dict[str, tuple[str, str, tuple[str, ...], tuple[str, ...]]] = {
    "left_forearm": (
        "leftLowerArm",
        "leftHand",
        (
            "leftlowerarm",
            "lowerarm_l",
            "l_lowerarm",
            "leftforearm",
            "forearm_l",
            "l_forearm",
            "left_forearm",
            "left_lower_arm",
            "leftelbow",
            "elbow_l",
            "l_elbow",
            "j_bip_l_lowerarm",
        ),
        (
            "lefthand",
            "hand_l",
            "l_hand",
            "left_hand",
            "leftwrist",
            "wrist_l",
            "l_wrist",
            "left_wrist",
            "j_bip_l_hand",
        ),
    ),
    "right_forearm": (
        "rightLowerArm",
        "rightHand",
        (
            "rightlowerarm",
            "lowerarm_r",
            "r_lowerarm",
            "rightforearm",
            "forearm_r",
            "r_forearm",
            "right_forearm",
            "right_lower_arm",
            "rightelbow",
            "elbow_r",
            "r_elbow",
            "j_bip_r_lowerarm",
        ),
        (
            "righthand",
            "hand_r",
            "r_hand",
            "right_hand",
            "rightwrist",
            "wrist_r",
            "r_wrist",
            "right_wrist",
            "j_bip_r_hand",
        ),
    ),
    "left_shin": (
        "leftLowerLeg",
        "leftFoot",
        (
            "leftlowerleg",
            "lowerleg_l",
            "l_lowerleg",
            "leftshin",
            "shin_l",
            "l_shin",
            "left_shin",
            "left_lower_leg",
            "leftcalf",
            "calf_l",
            "j_bip_l_lowerleg",
        ),
        (
            "leftfoot",
            "foot_l",
            "l_foot",
            "left_foot",
            "leftankle",
            "ankle_l",
            "l_ankle",
            "j_bip_l_foot",
        ),
    ),
    "right_shin": (
        "rightLowerLeg",
        "rightFoot",
        (
            "rightlowerleg",
            "lowerleg_r",
            "r_lowerleg",
            "rightshin",
            "shin_r",
            "r_shin",
            "right_shin",
            "right_lower_leg",
            "rightcalf",
            "calf_r",
            "j_bip_r_lowerleg",
        ),
        (
            "rightfoot",
            "foot_r",
            "r_foot",
            "right_foot",
            "rightankle",
            "ankle_r",
            "r_ankle",
            "j_bip_r_foot",
        ),
    ),
}

# Fallback un-sided templates for minimal single-limb fixtures without L/R tags.
_GENERIC_CHAIN_FALLBACKS: dict[str, tuple[str, tuple[str, ...], tuple[str, ...]]] = {
    "forearm": (
        "forearm",
        ("lowerarm", "forearm", "elbow", "lower_arm"),
        ("hand", "wrist"),
    ),
    "shin": (
        "shin",
        ("lowerleg", "shin", "calf", "lower_leg"),
        ("foot", "ankle"),
    ),
}

_CHAIN_GROUPS: dict[str, tuple[str, ...]] = {
    "forearm": ("left_forearm", "right_forearm"),
    "shin": ("left_shin", "right_shin"),
}


class TwistConversionError(ValueError):
    """Base exception for twist bone generation failures."""


class TwistInputError(TwistConversionError):
    """Raised when glTF input structure, buffers, or CLI paths are invalid."""


class ChainNotFoundError(TwistConversionError):
    """Raised when a requested target bone chain cannot be resolved."""


@dataclass(frozen=True)
class ChainSpec:
    """Explicit specification of a target bone chain by node indices."""

    name: str
    source_node: int
    end_node: int


@dataclass(frozen=True)
class _ResolvedChain:
    name: str
    source_node: int
    end_node: int
    source_name: str
    end_name: str
    # None only when no weights are redistributed (see generate_twist_bones).
    source_joint_index: int | None
    end_joint_index: int | None
    matched_by: str


# ---------------------------------------------------------------------------
# Basic numeric & 3D linear algebra helpers (column-major 4x4, right-handed)
# ---------------------------------------------------------------------------


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _vec3_sub(
    a: Sequence[float], b: Sequence[float]
) -> tuple[float, float, float]:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _vec3_dot(a: Sequence[float], b: Sequence[float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _vec3_cross(
    a: Sequence[float], b: Sequence[float]
) -> tuple[float, float, float]:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _vec3_norm(v: Sequence[float]) -> float:
    return math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])


def _vec3_normalize(v: Sequence[float]) -> tuple[float, float, float]:
    length = _vec3_norm(v)
    if length <= _SEGMENT_EPSILON:
        raise TwistInputError("Cannot normalize a zero-length 3D vector.")
    return (v[0] / length, v[1] / length, v[2] / length)


def _quat_normalize(
    q: Sequence[float],
) -> tuple[float, float, float, float]:
    length = math.sqrt(q[0] * q[0] + q[1] * q[1] + q[2] * q[2] + q[3] * q[3])
    if length <= 1e-12:
        return (0.0, 0.0, 0.0, 1.0)
    return (q[0] / length, q[1] / length, q[2] / length, q[3] / length)


def _quat_mul(
    a: Sequence[float], b: Sequence[float]
) -> tuple[float, float, float, float]:
    ax, ay, az, aw = a[0], a[1], a[2], a[3]
    bx, by, bz, bw = b[0], b[1], b[2], b[3]
    return (
        aw * bx + ax * bw + ay * bz - az * by,
        aw * by - ax * bz + ay * bw + az * bx,
        aw * bz + ax * by - ay * bx + az * bw,
        aw * bw - ax * bx - ay * by - az * bz,
    )


def quat_from_axis_angle(
    axis: Sequence[float], angle_rad: float
) -> tuple[float, float, float, float]:
    """Build a unit glTF quaternion ``(x, y, z, w)`` from axis and angle."""
    ux, uy, uz = _vec3_normalize(axis)
    half = 0.5 * angle_rad
    s = math.sin(half)
    c = math.cos(half)
    return (ux * s, uy * s, uz * s, c)


def _extract_roll_angle(
    q_delta: Sequence[float], axis: Sequence[float]
) -> float:
    """Extract swing-twist roll angle (radians) around ``axis`` from ``q_delta``."""
    ux, uy, uz = _vec3_normalize(axis)
    qx, qy, qz, qw = _quat_normalize(q_delta)
    if qw < 0.0:
        qx, qy, qz, qw = -qx, -qy, -qz, -qw
    proj = qx * ux + qy * uy + qz * uz
    return 2.0 * math.atan2(proj, qw)


def _mat4_identity() -> list[float]:
    return [
        1.0, 0.0, 0.0, 0.0,
        0.0, 1.0, 0.0, 0.0,
        0.0, 0.0, 1.0, 0.0,
        0.0, 0.0, 0.0, 1.0,
    ]


def _mat4_mul(a: Sequence[float], b: Sequence[float]) -> list[float]:
    """Multiply two column-major 4x4 matrices: ``a * b``."""
    out = [0.0] * 16
    for col in range(4):
        b0 = b[col * 4 + 0]
        b1 = b[col * 4 + 1]
        b2 = b[col * 4 + 2]
        b3 = b[col * 4 + 3]
        for row in range(4):
            out[col * 4 + row] = (
                a[0 * 4 + row] * b0
                + a[1 * 4 + row] * b1
                + a[2 * 4 + row] * b2
                + a[3 * 4 + row] * b3
            )
    return out


def _mat4_from_trs(
    translation: Sequence[float] = (0.0, 0.0, 0.0),
    rotation: Sequence[float] = (0.0, 0.0, 0.0, 1.0),
    scale: Sequence[float] = (1.0, 1.0, 1.0),
) -> list[float]:
    """Construct column-major ``T * R * S`` matrix."""
    tx, ty, tz = translation[0], translation[1], translation[2]
    x, y, z, w = _quat_normalize(rotation)
    sx, sy, sz = scale[0], scale[1], scale[2]

    xx = x * x
    yy = y * y
    zz = z * z
    xy = x * y
    xz = x * z
    yz = y * z
    wx = w * x
    wy = w * y
    wz = w * z

    r00 = 1.0 - 2.0 * (yy + zz)
    r10 = 2.0 * (xy + wz)
    r20 = 2.0 * (xz - wy)

    r01 = 2.0 * (xy - wz)
    r11 = 1.0 - 2.0 * (xx + zz)
    r21 = 2.0 * (yz + wx)

    r02 = 2.0 * (xz + wy)
    r12 = 2.0 * (yz - wx)
    r22 = 1.0 - 2.0 * (xx + yy)

    return [
        r00 * sx, r10 * sx, r20 * sx, 0.0,
        r01 * sy, r11 * sy, r21 * sy, 0.0,
        r02 * sz, r12 * sz, r22 * sz, 0.0,
        float(tx), float(ty), float(tz), 1.0,
    ]


def _mat4_invert(m: Sequence[float]) -> list[float]:
    """Invert a column-major 4x4 matrix via Gauss-Jordan with partial pivoting."""
    aug: list[list[float]] = []
    for row in range(4):
        aug.append(
            [
                float(m[0 * 4 + row]),
                float(m[1 * 4 + row]),
                float(m[2 * 4 + row]),
                float(m[3 * 4 + row]),
                1.0 if row == 0 else 0.0,
                1.0 if row == 1 else 0.0,
                1.0 if row == 2 else 0.0,
                1.0 if row == 3 else 0.0,
            ]
        )

    for col in range(4):
        pivot_row = max(range(col, 4), key=lambda r: abs(aug[r][col]))
        pivot_val = aug[pivot_row][col]
        if abs(pivot_val) <= 1e-14:
            raise TwistInputError(
                "Encountered singular 4x4 transform matrix; cannot invert."
            )
        if pivot_row != col:
            aug[col], aug[pivot_row] = aug[pivot_row], aug[col]

        inv_pivot = 1.0 / aug[col][col]
        for j in range(col, 8):
            aug[col][j] *= inv_pivot

        for r in range(4):
            if r == col:
                continue
            factor = aug[r][col]
            if factor != 0.0:
                for j in range(col, 8):
                    aug[r][j] -= factor * aug[col][j]

    inv = [0.0] * 16
    for col in range(4):
        for row in range(4):
            inv[col * 4 + row] = aug[row][4 + col]
    return inv


def _mat4_transform_point(
    m: Sequence[float], p: Sequence[float]
) -> tuple[float, float, float]:
    """Transform a 3D point ``(x, y, z, 1)`` by column-major 4x4 matrix ``m``."""
    x, y, z = p[0], p[1], p[2]
    return (
        m[0] * x + m[4] * y + m[8] * z + m[12],
        m[1] * x + m[5] * y + m[9] * z + m[13],
        m[2] * x + m[6] * y + m[10] * z + m[14],
    )


def _node_local_matrix(
    node: Mapping[str, Any],
    node_idx: int,
    *,
    delta_rotation: Sequence[float] | None = None,
) -> list[float]:
    """Compute a node's local 4x4 matrix, validating glTF transform fields."""
    if "matrix" in node:
        mat = node["matrix"]
        if (
            not isinstance(mat, list)
            or len(mat) != 16
            or not all(_is_finite_number(v) for v in mat)
        ):
            raise TwistInputError(
                f"Invalid glTF input: nodes[{node_idx}].matrix must be a list of 16 finite numbers."
            )
        base = [float(v) for v in mat]
        if delta_rotation is not None:
            return _mat4_mul(base, _mat4_from_trs(rotation=delta_rotation))
        return base

    t = node.get("translation", [0.0, 0.0, 0.0])
    r = node.get("rotation", [0.0, 0.0, 0.0, 1.0])
    s = node.get("scale", [1.0, 1.0, 1.0])

    if not isinstance(t, list) or len(t) != 3 or not all(_is_finite_number(v) for v in t):
        raise TwistInputError(
            f"Invalid glTF input: nodes[{node_idx}].translation must be 3 finite numbers."
        )
    if not isinstance(r, list) or len(r) != 4 or not all(_is_finite_number(v) for v in r):
        raise TwistInputError(
            f"Invalid glTF input: nodes[{node_idx}].rotation must be 4 finite numbers."
        )
    if not isinstance(s, list) or len(s) != 3 or not all(_is_finite_number(v) for v in s):
        raise TwistInputError(
            f"Invalid glTF input: nodes[{node_idx}].scale must be 3 finite numbers."
        )

    eff_r: Sequence[float] = r
    if delta_rotation is not None:
        eff_r = _quat_mul(r, delta_rotation)
    return _mat4_from_trs(t, eff_r, s)


def _build_parent_map(nodes: Sequence[Mapping[str, Any]]) -> dict[int, int]:
    """Validate node hierarchy and return ``child_idx -> parent_idx`` map."""
    num_nodes = len(nodes)
    parent_map: dict[int, int] = {}
    for idx, node in enumerate(nodes):
        if not isinstance(node, Mapping):
            raise TwistInputError(
                f"Invalid glTF input: nodes[{idx}] must be an object (dict)."
            )
        children = node.get("children")
        if children is None:
            continue
        if not isinstance(children, list):
            raise TwistInputError(
                f"Invalid glTF input: nodes[{idx}].children must be a list."
            )
        for child_idx in children:
            if not _is_int(child_idx) or child_idx < 0 or child_idx >= num_nodes:
                raise TwistInputError(
                    f"Invalid glTF input: nodes[{idx}].children contains invalid node index {child_idx!r}."
                )
            if child_idx == idx:
                raise TwistInputError(
                    f"Invalid glTF input: nodes[{idx}] cannot list itself as a child."
                )
            if child_idx in parent_map:
                raise TwistInputError(
                    f"Invalid glTF input: node {child_idx} has multiple parents "
                    f"({parent_map[child_idx]} and {idx})."
                )
            parent_map[child_idx] = idx

    for idx in range(num_nodes):
        seen: set[int] = set()
        cur: int | None = idx
        while cur is not None:
            if cur in seen:
                raise TwistInputError(
                    f"Invalid glTF input: node hierarchy contains a cycle involving node {cur}."
                )
            seen.add(cur)
            cur = parent_map.get(cur)

    return parent_map


def _is_descendant(
    parent_map: Mapping[int, int], ancestor_idx: int, node_idx: int
) -> bool:
    cur = parent_map.get(node_idx)
    while cur is not None:
        if cur == ancestor_idx:
            return True
        cur = parent_map.get(cur)
    return False


def _compute_world_matrices(
    nodes: Sequence[Mapping[str, Any]],
    parent_map: Mapping[int, int],
    *,
    delta_rotations: Mapping[int, Sequence[float]] | None = None,
) -> list[list[float]]:
    """Compute world 4x4 matrices for all nodes in hierarchy order."""
    world: list[list[float] | None] = [None] * len(nodes)

    def resolve(idx: int) -> list[float]:
        cached = world[idx]
        if cached is not None:
            return cached
        delta = delta_rotations.get(idx) if delta_rotations is not None else None
        local = _node_local_matrix(nodes[idx], idx, delta_rotation=delta)
        parent = parent_map.get(idx)
        mat = local if parent is None else _mat4_mul(resolve(parent), local)
        world[idx] = mat
        return mat

    return [resolve(i) for i in range(len(nodes))]


# ---------------------------------------------------------------------------
# glTF 2.0 Buffer / BufferView / Accessor codec (embedded base64 data URIs)
# ---------------------------------------------------------------------------


def _decode_buffers(gltf: Mapping[str, Any]) -> list[bytes]:
    """Decode all glTF buffers from embedded base64 data URIs."""
    buffers = gltf.get("buffers")
    if not isinstance(buffers, list) or not buffers:
        raise TwistInputError(
            "Invalid glTF input: 'buffers' is missing or empty."
        )
    decoded: list[bytes] = []
    for idx, buf in enumerate(buffers):
        if not isinstance(buf, Mapping):
            raise TwistInputError(
                f"Invalid glTF input: buffers[{idx}] must be an object."
            )
        uri = buf.get("uri")
        if not isinstance(uri, str) or not uri:
            raise TwistInputError(
                f"Invalid glTF input: buffers[{idx}] has no embedded data URI "
                "(binary GLB chunks without URI are not supported in JSON-only mode)."
            )
        if not uri.startswith("data:"):
            raise TwistInputError(
                f"Invalid glTF input: buffers[{idx}].uri '{uri}' is an external URI; "
                "only embedded base64 data URIs are supported in JSON-only mode."
            )
        comma = uri.find(",")
        if comma < 0:
            raise TwistInputError(
                f"Invalid glTF input: buffers[{idx}].uri is not a valid data URI."
            )
        header = uri[5:comma]
        payload = uri[comma + 1 :]
        if ";base64" not in header.lower():
            raise TwistInputError(
                f"Invalid glTF input: buffers[{idx}].uri must be base64-encoded."
            )
        try:
            raw = base64.b64decode(payload, validate=True)
        except Exception as exc:
            raise TwistInputError(
                f"Invalid glTF input: buffers[{idx}].uri contains invalid base64: {exc}"
            ) from exc

        byte_length = buf.get("byteLength")
        if not _is_int(byte_length) or byte_length < 0:
            raise TwistInputError(
                f"Invalid glTF input: buffers[{idx}].byteLength must be a non-negative integer."
            )
        if len(raw) < byte_length:
            raise TwistInputError(
                f"Invalid glTF input: buffers[{idx}] decoded length ({len(raw)}) "
                f"is smaller than declared byteLength ({byte_length})."
            )
        decoded.append(raw[:byte_length])
    return decoded


def _decode_buffers_for_twist(
    gltf: Mapping[str, Any],
) -> tuple[list[bytes] | None, str | None]:
    """Decode embedded base64 buffers when available, or detect GLB JSON-only mode.

    - If all buffers use embedded base64 ``data:`` URIs, returns
      ``(decoded_buffers, None)`` for full twist bone + weight redistribution.
    - If ``buffers`` is absent/empty or contains GLB embedded buffer entries
      (omitting ``uri``), validates buffer metadata (rejecting external URIs
      and invalid base64 URIs) and returns ``(None, skip_reason)`` so
      ``generate_twist_bones`` adds twist bone nodes and
      ``VRMC_node_constraint`` roll drives in JSON without touching binary
      buffer data.
    """
    buffers = gltf.get("buffers")
    if buffers is None:
        return None, "no_binary_buffers_available"
    if not isinstance(buffers, list):
        raise TwistInputError(
            "Invalid glTF input: 'buffers' must be a list."
        )
    if not buffers:
        return None, "no_binary_buffers_available"

    has_glb_embedded = False
    for idx, buf in enumerate(buffers):
        if not isinstance(buf, Mapping):
            raise TwistInputError(
                f"Invalid glTF input: buffers[{idx}] must be an object."
            )
        byte_length = buf.get("byteLength")
        if not _is_int(byte_length) or byte_length < 0:
            raise TwistInputError(
                f"Invalid glTF input: buffers[{idx}].byteLength must be a non-negative integer."
            )
        if "uri" not in buf or buf.get("uri") is None:
            has_glb_embedded = True
            continue
        uri = buf.get("uri")
        if not isinstance(uri, str) or not uri:
            raise TwistInputError(
                f"Invalid glTF input: buffers[{idx}].uri must be a non-empty data URI string."
            )
        if not uri.startswith("data:"):
            raise TwistInputError(
                f"Invalid glTF input: buffers[{idx}].uri '{uri}' is an external URI; "
                "only embedded base64 data URIs or GLB embedded binary chunks are supported."
            )
        comma = uri.find(",")
        if comma < 0:
            raise TwistInputError(
                f"Invalid glTF input: buffers[{idx}].uri is not a valid data URI."
            )
        header = uri[5:comma]
        payload = uri[comma + 1 :]
        if ";base64" not in header.lower():
            raise TwistInputError(
                f"Invalid glTF input: buffers[{idx}].uri must be base64-encoded."
            )
        try:
            raw = base64.b64decode(payload, validate=True)
        except Exception as exc:
            raise TwistInputError(
                f"Invalid glTF input: buffers[{idx}].uri contains invalid base64: {exc}"
            ) from exc
        if len(raw) < byte_length:
            raise TwistInputError(
                f"Invalid glTF input: buffers[{idx}] decoded length ({len(raw)}) "
                f"is smaller than declared byteLength ({byte_length})."
            )

    if has_glb_embedded:
        return None, "glb_embedded_buffer_json_only_mode"

    return _decode_buffers(gltf), None


def _encode_data_uri(raw: bytes) -> str:
    return "data:application/octet-stream;base64," + base64.b64encode(raw).decode("ascii")


def _dequantize_component(value: int | float, component_type: int, normalized: bool) -> float:
    if not normalized or component_type == COMPONENT_FLOAT:
        return float(value)
    if component_type == COMPONENT_UNSIGNED_BYTE:
        return float(value) / 255.0
    if component_type == COMPONENT_UNSIGNED_SHORT:
        return float(value) / 65535.0
    if component_type == COMPONENT_BYTE:
        return max(float(value) / 127.0, -1.0)
    if component_type == COMPONENT_SHORT:
        return max(float(value) / 32767.0, -1.0)
    return float(value)


def _read_accessor(
    gltf: Mapping[str, Any],
    accessor_idx: int,
    decoded_buffers: Sequence[bytes],
    *,
    expected_types: frozenset[str] | None = None,
    allowed_components: frozenset[int] | None = None,
) -> tuple[list[tuple[float | int, ...]], dict[str, Any]]:
    """Decode a glTF accessor into a list of element tuples plus accessor dict."""
    accessors = gltf.get("accessors")
    buffer_views = gltf.get("bufferViews")
    if not isinstance(accessors, list) or not _is_int(accessor_idx) or not (0 <= accessor_idx < len(accessors)):
        raise TwistInputError(
            f"Invalid glTF input: accessor index {accessor_idx!r} is out of range."
        )
    acc = accessors[accessor_idx]
    if not isinstance(acc, Mapping):
        raise TwistInputError(
            f"Invalid glTF input: accessors[{accessor_idx}] must be an object."
        )
    if "sparse" in acc and acc["sparse"] is not None:
        raise TwistInputError(
            f"Unsupported glTF input: accessors[{accessor_idx}] uses sparse encoding, "
            "which is not supported by twist bone generation."
        )

    acc_type = acc.get("type")
    if acc_type not in _ACCESSOR_TYPE_COUNTS:
        raise TwistInputError(
            f"Invalid glTF input: accessors[{accessor_idx}].type {acc_type!r} is unsupported."
        )
    if expected_types is not None and acc_type not in expected_types:
        raise TwistInputError(
            f"Invalid glTF input: accessors[{accessor_idx}].type is {acc_type!r}, "
            f"expected one of {sorted(expected_types)}."
        )

    comp_type = acc.get("componentType")
    if comp_type not in _COMPONENT_STRUCT_FMT:
        raise TwistInputError(
            f"Invalid glTF input: accessors[{accessor_idx}].componentType {comp_type!r} is unsupported."
        )
    if allowed_components is not None and comp_type not in allowed_components:
        raise TwistInputError(
            f"Invalid glTF input: accessors[{accessor_idx}].componentType {comp_type!r} "
            f"is not allowed here (allowed: {sorted(allowed_components)})."
        )

    count = acc.get("count")
    if not _is_int(count) or count < 0:
        raise TwistInputError(
            f"Invalid glTF input: accessors[{accessor_idx}].count must be a non-negative integer."
        )

    bv_idx = acc.get("bufferView")
    if not isinstance(buffer_views, list) or not _is_int(bv_idx) or not (0 <= bv_idx < len(buffer_views)):
        raise TwistInputError(
            f"Invalid glTF input: accessors[{accessor_idx}].bufferView {bv_idx!r} is invalid or missing."
        )
    bv = buffer_views[bv_idx]
    if not isinstance(bv, Mapping):
        raise TwistInputError(
            f"Invalid glTF input: bufferViews[{bv_idx}] must be an object."
        )

    buf_idx = bv.get("buffer")
    if not _is_int(buf_idx) or not (0 <= buf_idx < len(decoded_buffers)):
        raise TwistInputError(
            f"Invalid glTF input: bufferViews[{bv_idx}].buffer {buf_idx!r} is out of range."
        )
    raw = decoded_buffers[buf_idx]

    bv_offset = bv.get("byteOffset", 0)
    bv_length = bv.get("byteLength")
    acc_offset = acc.get("byteOffset", 0)
    if not _is_int(bv_offset) or bv_offset < 0:
        raise TwistInputError(f"Invalid glTF input: bufferViews[{bv_idx}].byteOffset is invalid.")
    if not _is_int(bv_length) or bv_length < 0:
        raise TwistInputError(f"Invalid glTF input: bufferViews[{bv_idx}].byteLength is invalid.")
    if not _is_int(acc_offset) or acc_offset < 0:
        raise TwistInputError(f"Invalid glTF input: accessors[{accessor_idx}].byteOffset is invalid.")
    if bv_offset + bv_length > len(raw):
        raise TwistInputError(
            f"Invalid glTF input: bufferViews[{bv_idx}] exceeds buffer[{buf_idx}] byteLength."
        )

    fmt_char, comp_size = _COMPONENT_STRUCT_FMT[comp_type]
    num_comps = _ACCESSOR_TYPE_COUNTS[acc_type]
    elem_size = comp_size * num_comps
    byte_stride = bv.get("byteStride")
    if byte_stride is None:
        stride = elem_size
    else:
        if not _is_int(byte_stride) or byte_stride < elem_size:
            raise TwistInputError(
                f"Invalid glTF input: bufferViews[{bv_idx}].byteStride ({byte_stride!r}) "
                f"must be an integer >= element size ({elem_size})."
            )
        stride = byte_stride

    if count > 0:
        last_end = acc_offset + (count - 1) * stride + elem_size
        if last_end > bv_length:
            raise TwistInputError(
                f"Invalid glTF input: accessors[{accessor_idx}] exceeds bufferViews[{bv_idx}] bounds."
            )

    normalized = bool(acc.get("normalized", False))
    unpack_fmt = f"<{num_comps}{fmt_char}"
    struct_obj = struct.Struct(unpack_fmt)
    base = bv_offset + acc_offset

    items: list[tuple[float | int, ...]] = []
    for i in range(count):
        pos = base + i * stride
        vals = struct_obj.unpack_from(raw, pos)
        if comp_type == COMPONENT_FLOAT:
            if not all(math.isfinite(v) for v in vals):
                raise TwistInputError(
                    f"Invalid glTF input: accessors[{accessor_idx}] contains NaN or Infinity at element {i}."
                )
            items.append(vals)
        elif normalized:
            items.append(tuple(_dequantize_component(v, comp_type, True) for v in vals))
        else:
            items.append(vals)

    return items, dict(acc)


def _pack_accessor_data(
    values: Sequence[Sequence[float | int]],
    component_type: int,
    accessor_type: str,
) -> tuple[bytes, dict[str, Any]]:
    """Pack element sequences into little-endian bytes and accessor metadata."""
    fmt_char, _ = _COMPONENT_STRUCT_FMT[component_type]
    num_comps = _ACCESSOR_TYPE_COUNTS[accessor_type]
    struct_obj = struct.Struct(f"<{num_comps}{fmt_char}")

    chunks = bytearray()
    mins: list[float | int] | None = None
    maxs: list[float | int] | None = None

    for row in values:
        if len(row) != num_comps:
            raise TwistInputError(
                f"Internal packing mismatch: expected {num_comps} components, got {len(row)}."
            )
        if component_type == COMPONENT_FLOAT:
            floats = [float(v) for v in row]
            if not all(math.isfinite(v) for v in floats):
                raise TwistInputError("Cannot serialize NaN or Infinity into glTF accessor.")
            chunks.extend(struct_obj.pack(*floats))
            comp_vals: list[float | int] = floats
        else:
            ints = [int(v) for v in row]
            chunks.extend(struct_obj.pack(*ints))
            comp_vals = ints

        if mins is None or maxs is None:
            mins = list(comp_vals)
            maxs = list(comp_vals)
        else:
            for c in range(num_comps):
                if comp_vals[c] < mins[c]:
                    mins[c] = comp_vals[c]
                if comp_vals[c] > maxs[c]:
                    maxs[c] = comp_vals[c]

    meta: dict[str, Any] = {
        "componentType": component_type,
        "count": len(values),
        "type": accessor_type,
    }
    if mins is not None and maxs is not None and accessor_type in ("SCALAR", "VEC2", "VEC3", "VEC4"):
        meta["min"] = mins
        meta["max"] = maxs
    return bytes(chunks), meta


class _EmbeddedBufferBuilder:
    """Appends 4-byte-aligned bufferViews and accessors into one new glTF buffer."""

    def __init__(self, gltf: dict[str, Any]) -> None:
        self._gltf = gltf
        self._buf = bytearray()
        self._pending_views: list[dict[str, Any]] = []
        self._pending_accessors: list[dict[str, Any]] = []
        self._buffer_index = len(gltf.get("buffers", []))
        self._base_bv_index = len(gltf.get("bufferViews", []))
        self._base_acc_index = len(gltf.get("accessors", []))

    def add_accessor(
        self,
        values: Sequence[Sequence[float | int]],
        component_type: int,
        accessor_type: str,
        *,
        target: int | None = None,
    ) -> int:
        pad = (-len(self._buf)) % 4
        if pad:
            self._buf.extend(b"\x00" * pad)

        raw, acc_meta = _pack_accessor_data(values, component_type, accessor_type)
        byte_offset = len(self._buf)
        self._buf.extend(raw)

        bv: dict[str, Any] = {
            "buffer": self._buffer_index,
            "byteOffset": byte_offset,
            "byteLength": len(raw),
        }
        if target is not None:
            bv["target"] = target

        bv_index = self._base_bv_index + len(self._pending_views)
        self._pending_views.append(bv)

        acc_meta["bufferView"] = bv_index
        acc_meta["byteOffset"] = 0
        acc_index = self._base_acc_index + len(self._pending_accessors)
        self._pending_accessors.append(acc_meta)
        return acc_index

    def commit(self) -> None:
        if not self._pending_views:
            return
        self._gltf.setdefault("buffers", []).append(
            {
                "uri": _encode_data_uri(bytes(self._buf)),
                "byteLength": len(self._buf),
            }
        )
        self._gltf.setdefault("bufferViews", []).extend(self._pending_views)
        self._gltf.setdefault("accessors", []).extend(self._pending_accessors)

# ---------------------------------------------------------------------------
# Humanoid bone & chain resolution
# ---------------------------------------------------------------------------


def _normalize_bone_name(name: str) -> str:
    return "".join(ch for ch in name.lower() if ch.isalnum() or ch == "_")


def _extract_vrm_humanoid_bones(gltf: Mapping[str, Any]) -> dict[str, int]:
    """Extract humanoid bone name -> node index from VRM 1.0 or VRM 0.x extensions."""
    mapping: dict[str, int] = {}
    extensions = gltf.get("extensions")
    if not isinstance(extensions, Mapping):
        return mapping

    # VRM 1.0: extensions.VRMC_vrm.humanoid.humanBones.<bone>.node
    vrm1 = extensions.get("VRMC_vrm")
    if isinstance(vrm1, Mapping):
        humanoid = vrm1.get("humanoid")
        if isinstance(humanoid, Mapping):
            human_bones = humanoid.get("humanBones")
            if isinstance(human_bones, Mapping):
                for bone_name, entry in human_bones.items():
                    if isinstance(entry, Mapping) and _is_int(entry.get("node")):
                        mapping[bone_name] = int(entry["node"])

    # VRM 0.x: extensions.VRM.humanoid.humanBones = [{"bone": ..., "node": ...}]
    vrm0 = extensions.get("VRM")
    if isinstance(vrm0, Mapping):
        humanoid = vrm0.get("humanoid")
        if isinstance(humanoid, Mapping):
            human_bones = humanoid.get("humanBones")
            if isinstance(human_bones, list):
                for entry in human_bones:
                    if (
                        isinstance(entry, Mapping)
                        and isinstance(entry.get("bone"), str)
                        and _is_int(entry.get("node"))
                    ):
                        mapping.setdefault(entry["bone"], int(entry["node"]))

    return mapping


def _find_node_by_aliases(
    nodes: Sequence[Mapping[str, Any]], aliases: Sequence[str]
) -> int | None:
    alias_set = set(aliases)
    for idx, node in enumerate(nodes):
        name = node.get("name")
        if not isinstance(name, str):
            continue
        norm = _normalize_bone_name(name)
        compact = norm.replace("_", "")
        if norm in alias_set or compact in alias_set:
            return idx
    return None


def _try_resolve_named_chain(
    chain_name: str,
    nodes: Sequence[Mapping[str, Any]],
    humanoid_bones: Mapping[str, int],
) -> tuple[int, int, str] | None:
    if chain_name in _NAMED_CHAIN_TEMPLATES:
        vrm_src, vrm_end, src_aliases, end_aliases = _NAMED_CHAIN_TEMPLATES[chain_name]
        if vrm_src in humanoid_bones and vrm_end in humanoid_bones:
            return humanoid_bones[vrm_src], humanoid_bones[vrm_end], "vrm_humanoid"
        src_idx = _find_node_by_aliases(nodes, src_aliases)
        end_idx = _find_node_by_aliases(nodes, end_aliases)
        if src_idx is not None and end_idx is not None:
            return src_idx, end_idx, "node_name"
        return None

    if chain_name in _GENERIC_CHAIN_FALLBACKS:
        _, src_aliases, end_aliases = _GENERIC_CHAIN_FALLBACKS[chain_name]
        src_idx = _find_node_by_aliases(nodes, src_aliases)
        end_idx = _find_node_by_aliases(nodes, end_aliases)
        if src_idx is not None and end_idx is not None:
            return src_idx, end_idx, "node_name_generic"
        return None

    return None


def _find_chain_candidates(
    gltf: Mapping[str, Any],
    chains: Sequence[str | ChainSpec],
) -> list[tuple[str, int, int, str]]:
    """Resolve chain specifications to ``(name, source_node, end_node, matched_by)``."""
    nodes = gltf["nodes"]
    num_nodes = len(nodes)
    humanoid_bones = _extract_vrm_humanoid_bones(gltf)

    if isinstance(chains, (str, bytes)) or not chains:
        raise TwistInputError(
            "At least one target chain must be specified (e.g. ('forearm',))."
        )

    candidates: list[tuple[str, int, int, str]] = []
    for item in chains:
        if isinstance(item, ChainSpec):
            if not item.name or not isinstance(item.name, str):
                raise TwistInputError("ChainSpec.name must be a non-empty string.")
            if not _is_int(item.source_node) or not (0 <= item.source_node < num_nodes):
                raise ChainNotFoundError(
                    f"Chain '{item.name}': source_node {item.source_node!r} is out of range."
                )
            if not _is_int(item.end_node) or not (0 <= item.end_node < num_nodes):
                raise ChainNotFoundError(
                    f"Chain '{item.name}': end_node {item.end_node!r} is out of range."
                )
            candidates.append((item.name, item.source_node, item.end_node, "explicit"))
            continue

        if not isinstance(item, str):
            raise TwistInputError(
                f"Chain specification must be a string or ChainSpec, got {type(item).__name__}."
            )
        key = item.strip().lower()
        if key in _CHAIN_GROUPS:
            group_hits: list[tuple[str, int, int, str]] = []
            for member in _CHAIN_GROUPS[key]:
                found = _try_resolve_named_chain(member, nodes, humanoid_bones)
                if found is not None:
                    group_hits.append((member, found[0], found[1], found[2]))
            if not group_hits:
                fallback = _try_resolve_named_chain(key, nodes, humanoid_bones)
                if fallback is not None:
                    group_hits.append((key, fallback[0], fallback[1], fallback[2]))
            if not group_hits:
                raise ChainNotFoundError(
                    f"Target chain group '{item}' could not be found in VRM humanoid "
                    "metadata or node names."
                )
            candidates.extend(group_hits)
        elif key in _NAMED_CHAIN_TEMPLATES:
            found = _try_resolve_named_chain(key, nodes, humanoid_bones)
            if found is None:
                raise ChainNotFoundError(
                    f"Target chain '{item}' could not be found in VRM humanoid "
                    "metadata or node names."
                )
            candidates.append((key, found[0], found[1], found[2]))
        else:
            supported = sorted(set(_CHAIN_GROUPS) | set(_NAMED_CHAIN_TEMPLATES))
            raise TwistInputError(
                f"Unknown target chain '{item}'. Supported names: {', '.join(supported)}."
            )
    return candidates


def _select_skin_index(
    gltf: Mapping[str, Any], chains: Sequence[str | ChainSpec]
) -> int:
    """Pick the skin that deforms the target chains when the caller names none.

    An avatar often has one skin per mesh, and the first one may be the hair or
    the face, which never lists the forearm. Among the skins that a mesh uses,
    the one whose joints contain the most chain source bones wins; ties go to
    the lowest index.
    """
    try:
        sources = {src for _, src, _, _ in _find_chain_candidates(gltf, chains)}
    except TwistConversionError:
        return 0  # The caller resolves the chains again and reports this error.
    in_use = {n.get("skin") for n in gltf["nodes"] if isinstance(n, Mapping) and "mesh" in n}
    best_index, best_count = 0, 0
    for idx, skin in enumerate(gltf["skins"]):
        joints = skin.get("joints") if isinstance(skin, Mapping) else None
        if idx not in in_use or not isinstance(joints, list):
            continue
        count = sum(1 for src in sources if src in joints)
        if count > best_count:
            best_index, best_count = idx, count
    return best_index


def _resolve_target_chains(
    gltf: Mapping[str, Any],
    chains: Sequence[str | ChainSpec],
    skin_joints: Sequence[int],
    parent_map: Mapping[int, int],
    other_skin_joints: frozenset[int] = frozenset(),
) -> list[_ResolvedChain]:
    nodes = gltf["nodes"]
    num_nodes = len(nodes)
    joint_lookup = {node_idx: j_idx for j_idx, node_idx in enumerate(skin_joints)}
    candidates = _find_chain_candidates(gltf, chains)

    resolved: list[_ResolvedChain] = []
    seen_sources: set[int] = set()
    for name, src_idx, end_idx, matched_by in candidates:
        if src_idx == end_idx:
            raise ChainNotFoundError(
                f"Chain '{name}': source node ({src_idx}) and end node ({end_idx}) must be distinct."
            )
        if not (0 <= src_idx < num_nodes) or not (0 <= end_idx < num_nodes):
            raise ChainNotFoundError(
                f"Chain '{name}': node indices ({src_idx} -> {end_idx}) out of range."
            )
        if not _is_descendant(parent_map, src_idx, end_idx):
            raise ChainNotFoundError(
                f"Chain '{name}': end node {end_idx} ({nodes[end_idx].get('name', '<unnamed>')}) "
                f"is not a descendant of source node {src_idx} ({nodes[src_idx].get('name', '<unnamed>')})."
            )
        if src_idx not in joint_lookup and src_idx not in other_skin_joints:
            raise ChainNotFoundError(
                f"Chain '{name}': source node {src_idx} ({nodes[src_idx].get('name', '<unnamed>')}) "
                "is not listed in the target skin's joints."
            )
        if src_idx in seen_sources:
            raise TwistInputError(
                f"Duplicate target chain for source node {src_idx} (chain '{name}')."
            )
        seen_sources.add(src_idx)

        src_name = str(nodes[src_idx].get("name") or f"node_{src_idx}")
        end_name = str(nodes[end_idx].get("name") or f"node_{end_idx}")
        resolved.append(
            _ResolvedChain(
                name=name,
                source_node=src_idx,
                end_node=end_idx,
                source_name=src_name,
                end_name=end_name,
                source_joint_index=joint_lookup.get(src_idx),
                end_joint_index=joint_lookup.get(end_idx),
                matched_by=matched_by,
            )
        )
    return resolved


# ---------------------------------------------------------------------------
# Weight interpolation & 4-influence packing
# ---------------------------------------------------------------------------


def _blend_factor(u: float, interpolation: str) -> float:
    clamped = 0.0 if u < 0.0 else (1.0 if u > 1.0 else u)
    if interpolation == "smoothstep":
        return clamped * clamped * (3.0 - 2.0 * clamped)
    return clamped


def _dominant_cardinal_axis(unit_vec: Sequence[float]) -> tuple[str, bool]:
    ax, ay, az = abs(unit_vec[0]), abs(unit_vec[1]), abs(unit_vec[2])
    if ax >= ay and ax >= az:
        return "X", ax >= _CARDINAL_ALIGN_THRESHOLD
    if ay >= ax and ay >= az:
        return "Y", ay >= _CARDINAL_ALIGN_THRESHOLD
    return "Z", az >= _CARDINAL_ALIGN_THRESHOLD


def _unique_twist_name(
    base_name: str, existing_names: set[str]
) -> str:
    if base_name not in existing_names:
        existing_names.add(base_name)
        return base_name
    suffix = 2
    while f"{base_name}_{suffix}" in existing_names:
        suffix += 1
    candidate = f"{base_name}_{suffix}"
    existing_names.add(candidate)
    return candidate


def _pack_four_influences(
    weight_map: Mapping[int, float],
) -> tuple[tuple[int, int, int, int], tuple[float, float, float, float], bool]:
    """Pack joint->weight map into normalized glTF VEC4 (joints, weights)."""
    positive = [(j, w) for j, w in weight_map.items() if w > _WEIGHT_EPSILON]
    if not positive:
        raise TwistInputError("Cannot pack vertex with zero total skin weight.")

    positive.sort(key=lambda pair: (-pair[1], pair[0]))
    truncated = len(positive) > 4
    top = positive[:4]

    total = sum(w for _, w in top)
    if total <= _WEIGHT_EPSILON:
        raise TwistInputError("Vertex skin weights summed to zero after filtering.")

    f32_weights = [struct.unpack("<f", struct.pack("<f", w / total))[0] for _, w in top]
    residual = 1.0 - sum(f32_weights)
    f32_weights[0] = struct.unpack("<f", struct.pack("<f", f32_weights[0] + residual))[0]

    joints = [j for j, _ in top]
    while len(joints) < 4:
        joints.append(0)
        f32_weights.append(0.0)

    return (
        (joints[0], joints[1], joints[2], joints[3]),
        (f32_weights[0], f32_weights[1], f32_weights[2], f32_weights[3]),
        truncated,
    )


# ---------------------------------------------------------------------------
# Public inspection & conversion API
# ---------------------------------------------------------------------------


def _validate_base_gltf(gltf: Any) -> None:
    if not isinstance(gltf, dict):
        raise TwistInputError(
            f"glTF root must be a JSON object (dict), got {type(gltf).__name__}."
        )
    if "nodes" not in gltf or not isinstance(gltf["nodes"], list) or not gltf["nodes"]:
        raise TwistInputError(
            "Invalid glTF input: 'nodes' is missing or empty."
        )
    if "skins" not in gltf or not isinstance(gltf["skins"], list) or not gltf["skins"]:
        raise TwistInputError(
            "Invalid glTF input: 'skins' is missing or empty (cannot generate twist bones without a skin)."
        )
    if "meshes" not in gltf or not isinstance(gltf["meshes"], list) or not gltf["meshes"]:
        raise TwistInputError(
            "Invalid glTF input: 'meshes' is missing or empty."
        )


def read_primitive_skin_data(
    gltf: Mapping[str, Any],
    *,
    mesh_index: int = 0,
    primitive_index: int = 0,
) -> tuple[
    list[tuple[float, float, float]],
    list[tuple[int, int, int, int]],
    list[tuple[float, float, float, float]],
]:
    """Decode ``(positions, joints, weights)`` for a skinned mesh primitive."""
    _validate_base_gltf(gltf)
    decoded_buffers = _decode_buffers(gltf)
    prim = gltf["meshes"][mesh_index]["primitives"][primitive_index]
    attrs = prim["attributes"]
    positions_raw, _ = _read_accessor(
        gltf,
        attrs["POSITION"],
        decoded_buffers,
        expected_types=frozenset({"VEC3"}),
        allowed_components=frozenset({COMPONENT_FLOAT}),
    )
    joints_raw, _ = _read_accessor(
        gltf,
        attrs["JOINTS_0"],
        decoded_buffers,
        expected_types=frozenset({"VEC4"}),
        allowed_components=frozenset({COMPONENT_UNSIGNED_BYTE, COMPONENT_UNSIGNED_SHORT}),
    )
    weights_raw, _ = _read_accessor(
        gltf,
        attrs["WEIGHTS_0"],
        decoded_buffers,
        expected_types=frozenset({"VEC4"}),
        allowed_components=frozenset(
            {COMPONENT_FLOAT, COMPONENT_UNSIGNED_BYTE, COMPONENT_UNSIGNED_SHORT}
        ),
    )
    positions = [(float(p[0]), float(p[1]), float(p[2])) for p in positions_raw]
    joints = [(int(j[0]), int(j[1]), int(j[2]), int(j[3])) for j in joints_raw]
    weights = [(float(w[0]), float(w[1]), float(w[2]), float(w[3])) for w in weights_raw]
    return positions, joints, weights

def generate_twist_bones(
    gltf: dict[str, Any],
    *,
    chains: Sequence[str | ChainSpec] = DEFAULT_CHAINS,
    twist_count: int = DEFAULT_TWIST_COUNT,
    skin_index: int | None = None,
    emit_constraints: bool = True,
    interpolation: str = DEFAULT_INTERPOLATION,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Synthesize virtual twist bones on target chains in a glTF JSON dict.

    Without ``skin_index``, the skin that deforms the target chains is used.

    Returns ``(converted_gltf, diff_report)``. Does not mutate ``gltf``.
    """
    _validate_base_gltf(gltf)

    if not _is_int(twist_count) or not (MIN_TWIST_COUNT <= twist_count <= MAX_TWIST_COUNT):
        raise TwistInputError(
            f"twist_count must be an integer between {MIN_TWIST_COUNT} and "
            f"{MAX_TWIST_COUNT}, got {twist_count!r}."
        )
    if interpolation not in SUPPORTED_INTERPOLATIONS:
        raise TwistInputError(
            f"interpolation must be one of {sorted(SUPPORTED_INTERPOLATIONS)}, "
            f"got {interpolation!r}."
        )
    if not isinstance(emit_constraints, bool):
        raise TwistInputError(
            f"emit_constraints must be a bool, got {type(emit_constraints).__name__}."
        )

    skins = gltf["skins"]
    target_skin_idx = (
        _select_skin_index(gltf, chains) if skin_index is None else skin_index
    )
    if not _is_int(target_skin_idx) or not (0 <= target_skin_idx < len(skins)):
        raise TwistInputError(
            f"Invalid skin_index {target_skin_idx!r}; glTF has {len(skins)} skin(s)."
        )

    skin_orig = skins[target_skin_idx]
    if not isinstance(skin_orig, Mapping):
        raise TwistInputError(f"Invalid glTF input: skins[{target_skin_idx}] must be an object.")
    orig_joints = skin_orig.get("joints")
    if not isinstance(orig_joints, list) or not orig_joints:
        raise TwistInputError(
            f"Invalid glTF input: skins[{target_skin_idx}].joints is missing or empty."
        )

    nodes_orig = gltf["nodes"]
    num_orig_nodes = len(nodes_orig)
    for j_pos, j_node in enumerate(orig_joints):
        if not _is_int(j_node) or not (0 <= j_node < num_orig_nodes):
            raise TwistInputError(
                f"Invalid glTF input: skins[{target_skin_idx}].joints[{j_pos}] = {j_node!r} is out of range."
            )

    parent_map = _build_parent_map(nodes_orig)
    world_bind = _compute_world_matrices(nodes_orig, parent_map)
    decoded_buffers, binary_skip_reason = _decode_buffers_for_twist(gltf)

    # Without readable buffers only nodes and constraints are added, so chains
    # deformed by different skins can be handled together.
    other_skin_joints: frozenset[int] = frozenset()
    if skin_index is None and decoded_buffers is None:
        other_skin_joints = frozenset(
            joint
            for skin in skins
            if isinstance(skin, Mapping) and isinstance(skin.get("joints"), list)
            for joint in skin["joints"]
            if _is_int(joint)
        )
    resolved_chains = _resolve_target_chains(
        gltf, chains, orig_joints, parent_map, other_skin_joints
    )

    ibms: list[list[float]] = []
    if decoded_buffers is not None:
        ibm_acc_idx = skin_orig.get("inverseBindMatrices")
        if ibm_acc_idx is not None:
            raw_ibms, _ = _read_accessor(
                gltf,
                ibm_acc_idx,
                decoded_buffers,
                expected_types=frozenset({"MAT4"}),
                allowed_components=frozenset({COMPONENT_FLOAT}),
            )
            if len(raw_ibms) != len(orig_joints):
                raise TwistInputError(
                    f"Invalid glTF input: skins[{target_skin_idx}].inverseBindMatrices count "
                    f"({len(raw_ibms)}) does not match joints count ({len(orig_joints)})."
                )
            ibms = [[float(v) for v in mat] for mat in raw_ibms]
        else:
            ibms = [_mat4_identity() for _ in orig_joints]

    skinned_mesh_indices: list[int] = []
    seen_meshes: set[int] = set()
    for n_idx, node in enumerate(nodes_orig):
        if node.get("skin") == target_skin_idx:
            m_idx = node.get("mesh")
            if not _is_int(m_idx) or not (0 <= m_idx < len(gltf["meshes"])):
                raise TwistInputError(
                    f"Invalid glTF input: nodes[{n_idx}] references skin {target_skin_idx} "
                    f"with invalid mesh index {m_idx!r}."
                )
            if m_idx not in seen_meshes:
                seen_meshes.add(m_idx)
                skinned_mesh_indices.append(m_idx)

    if not skinned_mesh_indices:
        raise TwistInputError(
            f"Invalid glTF input: no node references skin {target_skin_idx} together with a mesh."
        )

    result = copy.deepcopy(gltf)
    out_nodes: list[dict[str, Any]] = result["nodes"]
    out_skin: dict[str, Any] = result["skins"][target_skin_idx]
    out_joints: list[int] = out_skin["joints"]
    joint_count_before = len(out_joints)

    existing_names = {
        str(n["name"]) for n in out_nodes if isinstance(n.get("name"), str)
    }

    added_bones_report: list[dict[str, Any]] = []
    roll_drives_report: list[dict[str, Any]] = []
    chains_report: list[dict[str, Any]] = []
    chain_runtime: list[dict[str, Any]] = []

    for chain in resolved_chains:
        w_src = world_bind[chain.source_node]
        w_src_inv = _mat4_invert(w_src)
        p_end_world = (
            world_bind[chain.end_node][12],
            world_bind[chain.end_node][13],
            world_bind[chain.end_node][14],
        )
        d_local = _mat4_transform_point(w_src_inv, p_end_world)
        seg_len = _vec3_norm(d_local)
        if seg_len <= _SEGMENT_EPSILON:
            raise TwistInputError(
                f"Chain '{chain.name}' ({chain.source_name} -> {chain.end_name}) "
                "has zero segment length; cannot place twist bones."
            )
        u_local = (d_local[0] / seg_len, d_local[1] / seg_len, d_local[2] / seg_len)
        cardinal_axis, axis_aligned = _dominant_cardinal_axis(u_local)
        ibm_src = ibms[chain.source_joint_index] if decoded_buffers is not None else None

        src_node_dict = out_nodes[chain.source_node]
        src_children = src_node_dict.setdefault("children", [])

        stations: list[tuple[float, int, str]] = [
            (0.0, chain.source_joint_index, chain.source_name)
        ]
        chain_added_bone_names: list[str] = []

        for k in range(1, twist_count + 1):
            frac = k / float(twist_count + 1)
            twist_name = _unique_twist_name(
                f"{chain.source_name}_twist_{k}", existing_names
            )
            local_offset = [
                d_local[0] * frac,
                d_local[1] * frac,
                d_local[2] * frac,
            ]

            new_node_idx = len(out_nodes)
            new_joint_idx: int | None = len(out_joints) if decoded_buffers is not None else None

            twist_node: dict[str, Any] = {
                "name": twist_name,
                "translation": local_offset,
                "rotation": [0.0, 0.0, 0.0, 1.0],
                "extras": {
                    "vrm_convert_twist": {
                        "chain": chain.name,
                        "source_node": chain.source_node,
                        "end_node": chain.end_node,
                        "axial_fraction": frac,
                        "roll_source_node": chain.end_node,
                        "roll_weight": frac,
                        "roll_axis": cardinal_axis,
                        "roll_axis_vector": [u_local[0], u_local[1], u_local[2]],
                        "axis_aligned": axis_aligned,
                    }
                },
            }

            if emit_constraints:
                twist_node["extensions"] = {
                    "VRMC_node_constraint": {
                        "specVersion": "1.0",
                        "constraint": {
                            "roll": {
                                "source": chain.end_node,
                                "rollAxis": cardinal_axis,
                                "weight": frac,
                            }
                        },
                    }
                }

            out_nodes.append(twist_node)
            src_children.append(new_node_idx)

            if decoded_buffers is not None and ibm_src is not None and new_joint_idx is not None:
                out_joints.append(new_node_idx)
                inv_local_t = _mat4_from_trs(
                    translation=(-local_offset[0], -local_offset[1], -local_offset[2])
                )
                ibm_twist = _mat4_mul(inv_local_t, ibm_src)
                ibms.append(ibm_twist)
                stations.append((frac, new_joint_idx, twist_name))

            chain_added_bone_names.append(twist_name)

            added_bones_report.append(
                {
                    "chain": chain.name,
                    "name": twist_name,
                    "node_index": new_node_idx,
                    "joint_index": new_joint_idx,
                    "parent_node_index": chain.source_node,
                    "parent_name": chain.source_name,
                    "axial_fraction": frac,
                    "translation": local_offset,
                    "rotation": [0.0, 0.0, 0.0, 1.0],
                }
            )
            roll_drives_report.append(
                {
                    "chain": chain.name,
                    "target_node_index": new_node_idx,
                    "target_name": twist_name,
                    "roll_source_node_index": chain.end_node,
                    "roll_source_name": chain.end_name,
                    "roll_weight": frac,
                    "roll_axis": cardinal_axis,
                    "roll_axis_vector": [u_local[0], u_local[1], u_local[2]],
                    "axis_aligned": axis_aligned,
                    "vrmc_node_constraint_emitted": emit_constraints,
                }
            )

        if chain.end_joint_index is not None:
            stations.append((1.0, chain.end_joint_index, chain.end_name))

        chains_report.append(
            {
                "name": chain.name,
                "source_node_index": chain.source_node,
                "source_name": chain.source_name,
                "end_node_index": chain.end_node,
                "end_name": chain.end_name,
                "matched_by": chain.matched_by,
                "segment_length": seg_len,
                "roll_axis": cardinal_axis,
                "roll_axis_vector": [u_local[0], u_local[1], u_local[2]],
                "axis_aligned": axis_aligned,
                "added_bones": chain_added_bone_names,
            }
        )

        chain_runtime.append(
            {
                "chain": chain,
                "ibm_src": ibm_src,
                "d_local": d_local,
                "d_len_sq": seg_len * seg_len,
                "stations": stations,
                "redistributed_vertices": 0,
                "weight_before_by_joint": {},
                "weight_after_by_joint": {},
            }
        )

    if emit_constraints:
        ext_used = result.setdefault("extensionsUsed", [])
        if not isinstance(ext_used, list):
            raise TwistInputError("Invalid glTF input: 'extensionsUsed' must be a list.")
        if "VRMC_node_constraint" not in ext_used:
            ext_used.append("VRMC_node_constraint")

    total_vertices_inspected = 0
    total_redistributed = 0
    total_untouched = 0
    total_truncated = 0
    max_weight_sum_error = 0.0
    per_primitive_report: list[dict[str, Any]] = []
    joint_count_after = len(out_joints)
    if joint_count_after > 65535:
        raise TwistInputError(
            f"Skin joint count ({joint_count_after}) exceeds glTF UNSIGNED_SHORT limit (65535)."
        )

    if decoded_buffers is not None:
        buf_builder = _EmbeddedBufferBuilder(result)
        new_ibm_acc_idx = buf_builder.add_accessor(ibms, COMPONENT_FLOAT, "MAT4")
        out_skin["inverseBindMatrices"] = new_ibm_acc_idx
        found_skinned_primitive = False

        for mesh_idx in skinned_mesh_indices:
            mesh = result["meshes"][mesh_idx]
            if not isinstance(mesh, Mapping):
                raise TwistInputError(f"Invalid glTF input: meshes[{mesh_idx}] must be an object.")
            primitives = mesh.get("primitives")
            if not isinstance(primitives, list) or not primitives:
                raise TwistInputError(
                    f"Invalid glTF input: meshes[{mesh_idx}].primitives is missing or empty."
                )

            for prim_idx, prim in enumerate(primitives):
                if not isinstance(prim, Mapping):
                    raise TwistInputError(
                        f"Invalid glTF input: meshes[{mesh_idx}].primitives[{prim_idx}] must be an object."
                    )
                attrs = prim.get("attributes")
                if not isinstance(attrs, Mapping):
                    continue
                if not all(k in attrs for k in ("POSITION", "JOINTS_0", "WEIGHTS_0")):
                    continue

                found_skinned_primitive = True
                positions, _ = _read_accessor(
                    gltf,
                    attrs["POSITION"],
                    decoded_buffers,
                    expected_types=frozenset({"VEC3"}),
                    allowed_components=frozenset({COMPONENT_FLOAT}),
                )
                joints_orig_data, joints_acc_meta = _read_accessor(
                    gltf,
                    attrs["JOINTS_0"],
                    decoded_buffers,
                    expected_types=frozenset({"VEC4"}),
                    allowed_components=frozenset(
                        {COMPONENT_UNSIGNED_BYTE, COMPONENT_UNSIGNED_SHORT}
                    ),
                )
                weights_orig_data, _ = _read_accessor(
                    gltf,
                    attrs["WEIGHTS_0"],
                    decoded_buffers,
                    expected_types=frozenset({"VEC4"}),
                    allowed_components=frozenset(
                        {COMPONENT_FLOAT, COMPONENT_UNSIGNED_BYTE, COMPONENT_UNSIGNED_SHORT}
                    ),
                )

                v_count = len(positions)
                if len(joints_orig_data) != v_count or len(weights_orig_data) != v_count:
                    raise TwistInputError(
                        f"Invalid glTF input: meshes[{mesh_idx}].primitives[{prim_idx}] "
                        "attribute vertex counts mismatch "
                        f"(POSITION={v_count}, JOINTS_0={len(joints_orig_data)}, WEIGHTS_0={len(weights_orig_data)})."
                    )

                new_joints_data: list[tuple[int, int, int, int]] = []
                new_weights_data: list[tuple[float, float, float, float]] = []
                prim_redistributed = 0
                prim_untouched = 0
                prim_truncated = 0

                for v_idx in range(v_count):
                    pos = positions[v_idx]
                    j_tuple = joints_orig_data[v_idx]
                    w_tuple = weights_orig_data[v_idx]

                    w_map: dict[int, float] = {}
                    for slot in range(4):
                        j_val = int(j_tuple[slot])
                        w_val = float(w_tuple[slot])
                        if w_val > _WEIGHT_EPSILON:
                            if j_val < 0 or j_val >= joint_count_before:
                                raise TwistInputError(
                                    f"Invalid glTF input: meshes[{mesh_idx}].primitives[{prim_idx}] "
                                    f"vertex {v_idx} references out-of-range joint index {j_val}."
                                )
                            w_map[j_val] = w_map.get(j_val, 0.0) + w_val

                    vertex_modified = False
                    for cr in chain_runtime:
                        chain: _ResolvedChain = cr["chain"]
                        src_j = chain.source_joint_index
                        w_src = w_map.get(src_j, 0.0)
                        if w_src <= _WEIGHT_EPSILON:
                            continue

                        p_local = _mat4_transform_point(cr["ibm_src"], pos)
                        t = _vec3_dot(p_local, cr["d_local"]) / cr["d_len_sq"]
                        if not (_AXIAL_BOUNDARY_EPS < t < 1.0 - _AXIAL_BOUNDARY_EPS):
                            continue

                        end_j = chain.end_joint_index
                        w_end = w_map.get(end_j, 0.0) if end_j is not None else 0.0
                        w_pool = w_src + w_end

                        cr["weight_before_by_joint"][src_j] = (
                            cr["weight_before_by_joint"].get(src_j, 0.0) + w_src
                        )
                        if end_j is not None and w_end > _WEIGHT_EPSILON:
                            cr["weight_before_by_joint"][end_j] = (
                                cr["weight_before_by_joint"].get(end_j, 0.0) + w_end
                            )

                        w_map.pop(src_j, None)
                        if end_j is not None:
                            w_map.pop(end_j, None)

                        stations = cr["stations"]
                        if t >= stations[-1][0]:
                            j_hi = stations[-1][1]
                            w_map[j_hi] = w_map.get(j_hi, 0.0) + w_pool
                            cr["weight_after_by_joint"][j_hi] = (
                                cr["weight_after_by_joint"].get(j_hi, 0.0) + w_pool
                            )
                        else:
                            seg_i = 0
                            for idx_s in range(len(stations) - 1):
                                if stations[idx_s][0] <= t <= stations[idx_s + 1][0]:
                                    seg_i = idx_s
                                    break
                            s_lo, j_lo, _ = stations[seg_i]
                            s_hi, j_hi, _ = stations[seg_i + 1]
                            u = (t - s_lo) / (s_hi - s_lo)
                            alpha = _blend_factor(u, interpolation)
                            w_lo = (1.0 - alpha) * w_pool
                            w_hi = alpha * w_pool
                            if w_lo > _WEIGHT_EPSILON:
                                w_map[j_lo] = w_map.get(j_lo, 0.0) + w_lo
                                cr["weight_after_by_joint"][j_lo] = (
                                    cr["weight_after_by_joint"].get(j_lo, 0.0) + w_lo
                                )
                            if w_hi > _WEIGHT_EPSILON:
                                w_map[j_hi] = w_map.get(j_hi, 0.0) + w_hi
                                cr["weight_after_by_joint"][j_hi] = (
                                    cr["weight_after_by_joint"].get(j_hi, 0.0) + w_hi
                                )

                        cr["redistributed_vertices"] += 1
                        vertex_modified = True

                    if vertex_modified:
                        packed_j, packed_w, truncated = _pack_four_influences(w_map)
                        new_joints_data.append(packed_j)
                        new_weights_data.append(packed_w)
                        err = abs(sum(packed_w) - 1.0)
                        if err > max_weight_sum_error:
                            max_weight_sum_error = err
                        prim_redistributed += 1
                        if truncated:
                            prim_truncated += 1
                    else:
                        new_joints_data.append(
                            (int(j_tuple[0]), int(j_tuple[1]), int(j_tuple[2]), int(j_tuple[3]))
                        )
                        new_weights_data.append(
                            (float(w_tuple[0]), float(w_tuple[1]), float(w_tuple[2]), float(w_tuple[3]))
                        )
                        prim_untouched += 1

                total_vertices_inspected += v_count
                total_redistributed += prim_redistributed
                total_untouched += prim_untouched
                total_truncated += prim_truncated

                if prim_redistributed > 0:
                    orig_j_comp = joints_acc_meta["componentType"]
                    out_j_comp = (
                        COMPONENT_UNSIGNED_SHORT
                        if (orig_j_comp == COMPONENT_UNSIGNED_SHORT or joint_count_after > 256)
                        else COMPONENT_UNSIGNED_BYTE
                    )
                    new_j_acc = buf_builder.add_accessor(
                        new_joints_data, out_j_comp, "VEC4", target=34962
                    )
                    new_w_acc = buf_builder.add_accessor(
                        new_weights_data, COMPONENT_FLOAT, "VEC4", target=34962
                    )
                    prim["attributes"]["JOINTS_0"] = new_j_acc
                    prim["attributes"]["WEIGHTS_0"] = new_w_acc

                per_primitive_report.append(
                    {
                        "mesh_index": mesh_idx,
                        "primitive_index": prim_idx,
                        "total_vertices": v_count,
                        "redistributed_vertices": prim_redistributed,
                        "untouched_vertices": prim_untouched,
                        "truncated_to_4_influences": prim_truncated,
                    }
                )

        if not found_skinned_primitive:
            raise TwistInputError(
                f"Invalid glTF input: meshes referencing skin {target_skin_idx} "
                "contain no primitive with POSITION, JOINTS_0, and WEIGHTS_0 attributes."
            )

        buf_builder.commit()

    per_chain_weight_report: list[dict[str, Any]] = []
    for cr in chain_runtime:
        chain = cr["chain"]
        before_named = {
            str(out_nodes[out_joints[j]].get("name") or f"joint_{j}"): round(w, 6)
            for j, w in sorted(cr["weight_before_by_joint"].items())
        }
        after_named = {
            str(out_nodes[out_joints[j]].get("name") or f"joint_{j}"): round(w, 6)
            for j, w in sorted(cr["weight_after_by_joint"].items())
        }
        per_chain_weight_report.append(
            {
                "chain": chain.name,
                "redistributed_vertices": cr["redistributed_vertices"],
                "weight_sum_before_by_bone": before_named,
                "weight_sum_after_by_bone": after_named,
            }
        )

    diff_report: dict[str, Any] = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "skin_index": target_skin_idx,
        "twist_count_per_chain": twist_count,
        "interpolation": interpolation,
        "emit_constraints": emit_constraints,
        "chains": chains_report,
        "added_bones": added_bones_report,
        "roll_drives": roll_drives_report,
        "weight_redistribution": {
            "total_vertices_inspected": total_vertices_inspected,
            "redistributed_vertices": total_redistributed,
            "untouched_vertices": total_untouched,
            "truncated_to_4_influences": total_truncated,
            "max_weight_sum_error": max_weight_sum_error,
            "per_chain": per_chain_weight_report,
            "per_primitive": per_primitive_report,
        },
        "summary": {
            "chains_processed": len(resolved_chains),
            "bones_added": len(added_bones_report),
            "constraints_emitted": len(roll_drives_report) if emit_constraints else 0,
            "redistributed_vertices": total_redistributed,
            "untouched_vertices": total_untouched,
            "joint_count_before": joint_count_before,
            "joint_count_after": joint_count_after,
        },
    }
    if decoded_buffers is None:
        diff_report["weight_redistribution"]["skipped"] = True
        diff_report["weight_redistribution"]["skip_reason"] = binary_skip_reason
        diff_report["warnings"] = [
            "GLB embedded binary buffer (or missing data-URI buffers) detected: "
            "twist bone nodes and VRMC_node_constraint roll drives were added in "
            "JSON, while skin.joints/inverseBindMatrices expansion and "
            "JOINTS_0/WEIGHTS_0 vertex weight redistribution were skipped because "
            "modifying binary buffer data is out of scope."
        ]
    return result, diff_report


def build_not_applied_report(error: ChainNotFoundError) -> dict[str, Any]:
    """Report for a model that has no usable target chain, so nothing was added."""
    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "not_applied": {"reason": "target_chain_not_found", "detail": str(error)},
        "chains": [],
        "added_bones": [],
        "roll_drives": [],
        "summary": {
            "chains_processed": 0,
            "bones_added": 0,
            "constraints_emitted": 0,
            "redistributed_vertices": 0,
            "untouched_vertices": 0,
            "joint_count_before": 0,
            "joint_count_after": 0,
            "not_applied": "target_chain_not_found",
        },
    }

# ---------------------------------------------------------------------------
# LBS evaluation & cross-section collapse measurement (for verification)
# ---------------------------------------------------------------------------


_CARDINAL_AXIS_VECTORS: dict[str, tuple[float, float, float]] = {
    "X": (1.0, 0.0, 0.0),
    "Y": (0.0, 1.0, 0.0),
    "Z": (0.0, 0.0, 1.0),
}


def evaluate_lbs_positions(
    gltf: Mapping[str, Any],
    *,
    skin_index: int = 0,
    mesh_index: int = 0,
    primitive_index: int = 0,
    node_rotations: Mapping[int, Sequence[float]] | None = None,
    apply_roll_constraints: bool = True,
) -> list[tuple[float, float, float]]:
    """Evaluate Linear Blend Skinning (LBS) vertex positions for a posed glTF.

    ``node_rotations`` maps node index -> local delta rotation quaternion
    ``(x, y, z, w)`` applied relative to the node's bind rotation. When
    ``apply_roll_constraints`` is True, any ``VRMC_node_constraint`` Roll
    constraints (or fallback ``extras.vrm_convert_twist`` roll drive metadata)
    are evaluated automatically from their source node's delta rotation.
    """
    _validate_base_gltf(gltf)
    nodes = gltf["nodes"]
    parent_map = _build_parent_map(nodes)
    decoded_buffers = _decode_buffers(gltf)

    effective_deltas: dict[int, tuple[float, float, float, float]] = {}
    if node_rotations is not None:
        for n_idx, q in node_rotations.items():
            effective_deltas[int(n_idx)] = _quat_normalize(q)

    if apply_roll_constraints:
        for n_idx, node in enumerate(nodes):
            if n_idx in effective_deltas:
                continue
            roll_spec = None
            ext = node.get("extensions")
            if isinstance(ext, Mapping):
                nc = ext.get("VRMC_node_constraint")
                if isinstance(nc, Mapping):
                    constraint = nc.get("constraint")
                    if isinstance(constraint, Mapping) and isinstance(constraint.get("roll"), Mapping):
                        roll_spec = constraint["roll"]
            if roll_spec is not None:
                src_node = int(roll_spec["source"])
                axis_vec = _CARDINAL_AXIS_VECTORS[str(roll_spec["rollAxis"])]
                weight = float(roll_spec.get("weight", 1.0))
                src_delta = effective_deltas.get(src_node)
                if src_delta is not None:
                    roll_angle = _extract_roll_angle(src_delta, axis_vec)
                    effective_deltas[n_idx] = quat_from_axis_angle(axis_vec, weight * roll_angle)
            else:
                extras = node.get("extras")
                if isinstance(extras, Mapping) and isinstance(extras.get("vrm_convert_twist"), Mapping):
                    meta = extras["vrm_convert_twist"]
                    src_node = int(meta["roll_source_node"])
                    axis_vec = tuple(float(v) for v in meta["roll_axis_vector"])
                    weight = float(meta["roll_weight"])
                    src_delta = effective_deltas.get(src_node)
                    if src_delta is not None:
                        roll_angle = _extract_roll_angle(src_delta, axis_vec)
                        effective_deltas[n_idx] = quat_from_axis_angle(axis_vec, weight * roll_angle)

    world_pose = _compute_world_matrices(nodes, parent_map, delta_rotations=effective_deltas)

    mesh_world_inv = _mat4_identity()
    for n_idx, node in enumerate(nodes):
        if node.get("mesh") == mesh_index and node.get("skin") == skin_index:
            mesh_world_inv = _mat4_invert(world_pose[n_idx])
            break

    skin = gltf["skins"][skin_index]
    joints: Sequence[int] = skin["joints"]
    ibm_acc_idx = skin.get("inverseBindMatrices")
    if ibm_acc_idx is not None:
        raw_ibms, _ = _read_accessor(
            gltf,
            ibm_acc_idx,
            decoded_buffers,
            expected_types=frozenset({"MAT4"}),
            allowed_components=frozenset({COMPONENT_FLOAT}),
        )
        ibms = [[float(v) for v in mat] for mat in raw_ibms]
    else:
        ibms = [_mat4_identity() for _ in joints]

    joint_mats = [
        _mat4_mul(mesh_world_inv, _mat4_mul(world_pose[node_idx], ibms[j_idx]))
        for j_idx, node_idx in enumerate(joints)
    ]

    prim = gltf["meshes"][mesh_index]["primitives"][primitive_index]
    attrs = prim["attributes"]
    positions, _ = _read_accessor(
        gltf,
        attrs["POSITION"],
        decoded_buffers,
        expected_types=frozenset({"VEC3"}),
        allowed_components=frozenset({COMPONENT_FLOAT}),
    )
    joints_data, _ = _read_accessor(
        gltf,
        attrs["JOINTS_0"],
        decoded_buffers,
        expected_types=frozenset({"VEC4"}),
        allowed_components=frozenset({COMPONENT_UNSIGNED_BYTE, COMPONENT_UNSIGNED_SHORT}),
    )
    weights_data, _ = _read_accessor(
        gltf,
        attrs["WEIGHTS_0"],
        decoded_buffers,
        expected_types=frozenset({"VEC4"}),
        allowed_components=frozenset(
            {COMPONENT_FLOAT, COMPONENT_UNSIGNED_BYTE, COMPONENT_UNSIGNED_SHORT}
        ),
    )

    deformed: list[tuple[float, float, float]] = []
    for pos, j_row, w_row in zip(positions, joints_data, weights_data):
        sx = sy = sz = 0.0
        for slot in range(4):
            w = float(w_row[slot])
            if w == 0.0:
                continue
            jm = joint_mats[int(j_row[slot])]
            tx, ty, tz = _mat4_transform_point(jm, pos)
            sx += w * tx
            sy += w * ty
            sz += w * tz
        deformed.append((sx, sy, sz))
    return deformed


def measure_cross_section_retention(
    bind_positions: Sequence[Sequence[float]],
    posed_positions: Sequence[Sequence[float]],
    ring_indices: Sequence[int],
    axis: Sequence[float],
) -> dict[str, float]:
    """Measure cross-section radius and polygon area retention for an ordered ring."""
    if len(ring_indices) < 3:
        raise TwistInputError("A cross-section ring requires at least 3 vertex indices.")

    u = _vec3_normalize(axis)
    ref = (0.0, 1.0, 0.0) if abs(u[1]) < 0.9 else (1.0, 0.0, 0.0)
    e1 = _vec3_normalize(_vec3_cross(ref, u))
    e2 = _vec3_normalize(_vec3_cross(u, e1))

    def _ring_stats(pts: Sequence[Sequence[float]]) -> tuple[float, float, list[float]]:
        ring = [pts[i] for i in ring_indices]
        n = len(ring)
        cx = sum(p[0] for p in ring) / n
        cy = sum(p[1] for p in ring) / n
        cz = sum(p[2] for p in ring) / n

        coords_2d: list[tuple[float, float]] = []
        radii: list[float] = []
        for p in ring:
            rel = (p[0] - cx, p[1] - cy, p[2] - cz)
            x2 = _vec3_dot(rel, e1)
            y2 = _vec3_dot(rel, e2)
            coords_2d.append((x2, y2))
            radii.append(math.hypot(x2, y2))

        mean_r = sum(radii) / n
        shoelace = 0.0
        for i in range(n):
            x0, y0 = coords_2d[i]
            x1, y1 = coords_2d[(i + 1) % n]
            shoelace += x0 * y1 - x1 * y0
        area = 0.5 * abs(shoelace)
        return mean_r, area, radii

    bind_r, bind_area, bind_radii = _ring_stats(bind_positions)
    posed_r, posed_area, posed_radii = _ring_stats(posed_positions)

    if bind_r <= _SEGMENT_EPSILON or bind_area <= _SEGMENT_EPSILON:
        raise TwistInputError("Bind-pose cross-section ring is degenerate (zero radius or area).")

    per_vertex_ratios = [pr / br for pr, br in zip(posed_radii, bind_radii) if br > _SEGMENT_EPSILON]
    return {
        "bind_mean_radius": bind_r,
        "posed_mean_radius": posed_r,
        "radius_retention": posed_r / bind_r,
        "min_vertex_radius_retention": min(per_vertex_ratios) if per_vertex_ratios else 0.0,
        "bind_area": bind_area,
        "posed_area": posed_area,
        "area_retention": posed_area / bind_area,
    }


# ---------------------------------------------------------------------------
# Dry-run file conversion & CLI
# ---------------------------------------------------------------------------


def _validate_indent(indent: Any) -> int | None:
    if indent is None:
        return None
    if not _is_int(indent) or indent < 0:
        raise TwistInputError(
            f"indent must be a non-negative integer or None, got {indent!r}."
        )
    return indent


def _norm_path_key(path: Path) -> str:
    return os.path.normcase(str(path.resolve()))


def _validate_dry_run_paths(
    input_path: Path, output_path: Path, report_path: Path
) -> None:
    if not input_path.exists():
        raise TwistInputError(f"Input glTF JSON file does not exist: '{input_path}'.")
    if not input_path.is_file():
        raise TwistInputError(f"Input path is not a file: '{input_path}'.")

    in_key = _norm_path_key(input_path)
    out_key = _norm_path_key(output_path)
    rep_key = _norm_path_key(report_path)

    if out_key == in_key:
        raise TwistInputError(
            "Refusing to overwrite input file: output path resolves to the input file "
            f"('{input_path}')."
        )
    if rep_key == in_key:
        raise TwistInputError(
            "Refusing to overwrite input file: report path resolves to the input file "
            f"('{input_path}')."
        )
    if out_key == rep_key:
        raise TwistInputError(
            "Output path and report path must be distinct files "
            f"(both resolve to '{output_path}')."
        )


def dry_run_twist_file(
    input_path: str | Path,
    output_path: str | Path,
    report_path: str | Path,
    *,
    chains: Sequence[str | ChainSpec] = DEFAULT_CHAINS,
    twist_count: int = DEFAULT_TWIST_COUNT,
    skin_index: int | None = None,
    emit_constraints: bool = True,
    interpolation: str = DEFAULT_INTERPOLATION,
    indent: int | None = 2,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run dry-run twist bone generation on a glTF JSON file without modifying input."""
    valid_indent = _validate_indent(indent)
    in_path = Path(input_path)
    out_path = Path(output_path)
    rep_path = Path(report_path)

    _validate_dry_run_paths(in_path, out_path, rep_path)

    if glb_io.is_glb_path(in_path):
        try:
            glb_doc = glb_io.read_glb_file(in_path)
        except glb_io.GlbError as exc:
            raise TwistInputError(str(exc)) from exc

        converted_gltf, raw_report = generate_twist_bones(
            glb_doc.gltf,
            chains=chains,
            twist_count=twist_count,
            skin_index=skin_index,
            emit_constraints=emit_constraints,
            interpolation=interpolation,
        )
        diff_report = dict(raw_report)
        if glb_doc.unknown_chunks:
            diff_report["glb_unknown_chunks"] = [
                dict(chunk) for chunk in glb_doc.unknown_chunks
            ]

        try:
            out_glb_bytes = glb_io.build_glb(converted_gltf, glb_doc.bin_chunk)
        except glb_io.GlbError as exc:
            raise TwistInputError(
                f"Failed to build output GLB '{out_path}': {exc}"
            ) from exc

        try:
            report_text = (
                json.dumps(
                    diff_report,
                    indent=valid_indent,
                    ensure_ascii=False,
                    allow_nan=False,
                )
                + "\n"
            )
        except (TypeError, ValueError) as exc:
            raise TwistInputError(
                f"Failed to serialize twist conversion report to JSON: {exc}"
            ) from exc

        out_path.parent.mkdir(parents=True, exist_ok=True)
        rep_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(out_glb_bytes)
        rep_path.write_text(report_text, encoding="utf-8")
        return converted_gltf, diff_report

    try:
        raw_text = in_path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise TwistInputError(
            f"Failed to read input glTF JSON '{in_path}': {exc}"
        ) from exc

    try:
        gltf_data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise TwistInputError(
            f"Invalid JSON in input file '{in_path}' "
            f"(line {exc.lineno}, col {exc.colno}): {exc.msg}"
        ) from exc

    converted_gltf, diff_report = generate_twist_bones(
        gltf_data,
        chains=chains,
        twist_count=twist_count,
        skin_index=skin_index,
        emit_constraints=emit_constraints,
        interpolation=interpolation,
    )

    try:
        converted_text = (
            json.dumps(
                converted_gltf,
                indent=valid_indent,
                ensure_ascii=False,
                allow_nan=False,
            )
            + "\n"
        )
        report_text = (
            json.dumps(
                diff_report,
                indent=valid_indent,
                ensure_ascii=False,
                allow_nan=False,
            )
            + "\n"
        )
    except (TypeError, ValueError) as exc:
        raise TwistInputError(
            f"Failed to serialize twist conversion output to JSON: {exc}"
        ) from exc

    out_path.parent.mkdir(parents=True, exist_ok=True)
    rep_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(converted_text, encoding="utf-8")
    rep_path.write_text(report_text, encoding="utf-8")
    return converted_gltf, diff_report


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="convert_twist.py",
        description=(
            "Synthesize virtual twist bones on target limb chains in a glTF JSON "
            "file (dry-run). Writes converted glTF JSON and a diff report JSON to "
            "separate files without modifying the input file."
        ),
    )
    parser.add_argument(
        "input",
        help="Path to the input glTF JSON (.gltf/.json) or GLB/VRM (.vrm/.glb) file.",
    )
    parser.add_argument(
        "-o",
        "--output",
        default=None,
        help=(
            "Output path for converted glTF JSON or GLB/VRM "
            "(default: <input_dir>/<input_stem>.twist.<ext>)."
        ),
    )
    parser.add_argument(
        "--report",
        default=None,
        help=(
            "Output path for the diff report JSON "
            "(default: <input_dir>/<input_stem>.twist_report.json)."
        ),
    )
    parser.add_argument(
        "--chains",
        nargs="+",
        default=list(DEFAULT_CHAINS),
        help=(
            "Target chain names or groups (default: forearm). "
            "Supported: forearm, left_forearm, right_forearm, shin, left_shin, right_shin."
        ),
    )
    parser.add_argument(
        "--twist-count",
        type=int,
        default=DEFAULT_TWIST_COUNT,
        help=(
            f"Number of twist bones per chain ({MIN_TWIST_COUNT}-{MAX_TWIST_COUNT}, "
            f"default: {DEFAULT_TWIST_COUNT})."
        ),
    )
    parser.add_argument(
        "--skin-index",
        type=int,
        default=None,
        help="Index of the glTF skin to convert (default: 0).",
    )
    parser.add_argument(
        "--interpolation",
        choices=sorted(SUPPORTED_INTERPOLATIONS),
        default=DEFAULT_INTERPOLATION,
        help=f"Axial weight redistribution curve (default: {DEFAULT_INTERPOLATION}).",
    )
    parser.add_argument(
        "--no-constraints",
        action="store_true",
        help=(
            "Do not emit VRMC_node_constraint Roll nodes; output roll drive "
            "assignments only in extras metadata and diff report."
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
        else (
            in_path.with_name(f"{in_path.stem}.twist{in_path.suffix}")
            if glb_io.is_glb_path(in_path)
            else in_path.with_name(f"{in_path.stem}.twist.json")
        )
    )
    rep_path = (
        Path(args.report)
        if args.report is not None
        else in_path.with_name(f"{in_path.stem}.twist_report.json")
    )

    try:
        _, report = dry_run_twist_file(
            input_path=in_path,
            output_path=out_path,
            report_path=rep_path,
            chains=args.chains,
            twist_count=args.twist_count,
            skin_index=args.skin_index,
            emit_constraints=not args.no_constraints,
            interpolation=args.interpolation,
            indent=args.indent,
        )
    except (TwistConversionError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    s = report["summary"]
    print(
        f"Twist bone generation complete: "
        f"{s['chains_processed']} chain(s), {s['bones_added']} twist bone(s) added "
        f"(joints: {s['joint_count_before']} -> {s['joint_count_after']}), "
        f"{s['redistributed_vertices']} vertices redistributed, "
        f"{s['untouched_vertices']} untouched, "
        f"{s['constraints_emitted']} VRMC_node_constraint(s) emitted."
    )
    print(f"Converted JSON: {out_path}")
    print(f"Diff report:    {rep_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
