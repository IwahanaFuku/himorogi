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
  the chain, in every skin that lists it. Each vertex keeps its weight sum and
  its influences from other bones. Pass the GLB BIN chunk to
  ``generate_twist_bones_with_bin``; compressed meshes are left alone.
- Bones that get no weight are not added, and the report says why.
- Existing twist bones that nothing drives hand their weights over; a segment
  whose twist bones already follow the hand is left alone.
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
import re
import struct
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import glb_io
from convert_orientation import BinaryDataError, GltfBuffers, read_accessor_rows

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
_AXIS_TILT_EPSILON = 1e-4
_REST_MATRIX_EPSILON = 1e-4

# Twist bones an author already made: arm_twist, ForearmRoll_L, 左手捩.
_TWIST_NAME = re.compile(r"twist|(?<![a-z])roll|(?<=arm)roll|捩|捻|ねじ")

_CARDINAL_AXIS_VECTORS: dict[str, tuple[float, float, float]] = {
    "X": (1.0, 0.0, 0.0),
    "Y": (0.0, 1.0, 0.0),
    "Z": (0.0, 0.0, 1.0),
}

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
        if src_idx not in skin_joints and src_idx not in other_skin_joints:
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
                matched_by=matched_by,
            )
        )
    return resolved


# ---------------------------------------------------------------------------
# Weight interpolation & naming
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


@dataclass(frozen=True)
class _ChainPlan:
    """One chain, the bones to add for it, and the bones whose weights they take over."""

    chain: _ResolvedChain
    parent_node: int
    helper_nodes: tuple[int, ...]
    start: tuple[float, float, float]
    axis: tuple[float, float, float]
    bone_nodes: tuple[dict[str, Any], ...]
    bone_worlds: tuple[list[float], ...]
    roll_axis: str
    roll_axis_vector: tuple[float, float, float]
    axis_aligned: bool
    segment_length: float


@dataclass
class _ChainInSkin:
    """How one chain appears in one skin."""

    plan_index: int
    pool: dict[int, tuple[float, float, float, float]]
    end_joint: int | None
    skin_matrix: list[float]


@dataclass
class _VertexGroup:
    """Primitives that share the same position, joint and weight accessors."""

    skin: int
    primitives: list[tuple[int, int]]
    joint_accessors: list[int]
    weight_accessors: list[int]
    joint_rows: list[tuple[int, ...]]
    weight_rows: list[tuple[Any, ...]]
    changes: dict[int, list[tuple[int, Any]]]


def _reject_external_buffers(gltf: Mapping[str, Any]) -> None:
    buffers = gltf.get("buffers")
    for idx, buf in enumerate(buffers if isinstance(buffers, list) else []):
        uri = buf.get("uri") if isinstance(buf, Mapping) else None
        if isinstance(uri, str) and not uri.startswith("data:"):
            raise TwistInputError(
                f"Invalid glTF input: buffers[{idx}].uri '{uri}' is an external URI; "
                "only embedded base64 data URIs or GLB embedded binary chunks are supported."
            )


def _dicts(value: Any) -> list[Any]:
    return [v for v in value if isinstance(v, Mapping)] if isinstance(value, list) else []


def _descendants(nodes: Sequence[Mapping[str, Any]], root: int) -> list[int]:
    found: list[int] = []
    stack = list(nodes[root].get("children") or [])
    while stack:
        idx = stack.pop()
        found.append(idx)
        stack.extend(nodes[idx].get("children") or [])
    return found


def _node_constraint(node: Mapping[str, Any]) -> Mapping[str, Any]:
    """Return the ``{"roll" | "aim" | "rotation": {...}}`` object of a node, or ``{}``."""
    found: Any = node
    for key in ("extensions", "VRMC_node_constraint", "constraint"):
        found = found.get(key) if isinstance(found, Mapping) else None
    return found if isinstance(found, Mapping) else {}


def _self_moving_nodes(gltf: Mapping[str, Any]) -> set[int]:
    """Nodes that a constraint, a spring or an animation moves on its own."""
    nodes = gltf["nodes"]
    moving = {idx for idx, node in enumerate(nodes) if _node_constraint(node)}
    extensions = gltf.get("extensions") if isinstance(gltf.get("extensions"), Mapping) else {}
    spring = extensions.get("VRMC_springBone")
    for entry in _dicts(spring.get("springs") if isinstance(spring, Mapping) else None):
        moving.update(j["node"] for j in _dicts(entry.get("joints")) if _is_int(j.get("node")))
    vrm0 = extensions.get("VRM")
    secondary = vrm0.get("secondaryAnimation") if isinstance(vrm0, Mapping) else None
    for group in _dicts(secondary.get("boneGroups") if isinstance(secondary, Mapping) else None):
        for root in group.get("bones") or []:
            if _is_int(root) and 0 <= root < len(nodes):
                moving.update([root, *_descendants(nodes, root)])
    for animation in _dicts(gltf.get("animations")):
        for channel in _dicts(animation.get("channels")):
            target = channel.get("target")
            if isinstance(target, Mapping) and _is_int(target.get("node")):
                moving.add(target["node"])
    return moving


def _rotation_between(
    a: Sequence[float], b: Sequence[float]
) -> tuple[float, float, float, float]:
    """Shortest rotation from unit vector ``a`` to ``b`` (never opposite here)."""
    return _quat_normalize((*_vec3_cross(a, b), 1.0 + _vec3_dot(a, b)))


def _plan_chain(
    gltf: Mapping[str, Any],
    chain: _ResolvedChain,
    parent_map: Mapping[int, int],
    world: Sequence[Sequence[float]],
    moving: set[int],
    *,
    twist_count: int,
    emit_constraints: bool,
    existing_names: set[str],
) -> _ChainPlan:
    nodes = gltf["nodes"]
    start = tuple(world[chain.source_node][12:15])
    end = tuple(world[chain.end_node][12:15])
    # A Roll constraint compares rotations in the parent spaces of both nodes,
    # so the twist bones share the end bone's parent.
    parent = parent_map[chain.end_node]
    parent_inverse = _mat4_invert(world[parent])
    origin = _mat4_transform_point(parent_inverse, start)
    offset = _vec3_sub(_mat4_transform_point(parent_inverse, end), origin)
    length = _vec3_norm(offset)
    if length <= _SEGMENT_EPSILON:
        raise TwistInputError(
            f"Chain '{chain.name}' ({chain.source_name} -> {chain.end_name}) "
            "has zero segment length; cannot place twist bones."
        )
    direction = _vec3_normalize(offset)
    roll_axis, axis_aligned = _dominant_cardinal_axis(direction)

    # rollAxis can only be X, Y or Z, so a tilted segment needs a tilted bone.
    sign = 1.0 if _vec3_dot(_CARDINAL_AXIS_VECTORS[roll_axis], direction) > 0.0 else -1.0
    own_axis = tuple(sign * v for v in _CARDINAL_AXIS_VECTORS[roll_axis])
    rotation = (0.0, 0.0, 0.0, 1.0)
    if _vec3_norm(_vec3_sub(own_axis, direction)) > _AXIS_TILT_EPSILON:
        rotation = _rotation_between(own_axis, direction)

    in_end = {chain.end_node, *_descendants(nodes, chain.end_node)}
    humanoid = set(_extract_vrm_humanoid_bones(gltf).values())
    on_path = set()
    cur = parent
    while cur != chain.source_node:
        on_path.add(cur)
        cur = parent_map[cur]

    def moves(idx: int) -> bool:
        while idx != chain.source_node:
            if idx in moving:
                return True
            idx = parent_map[idx]
        return False

    helpers = tuple(
        idx
        for idx in sorted(_descendants(nodes, chain.source_node))
        if idx not in in_end
        and idx not in humanoid
        and not moves(idx)
        and (idx in on_path or _TWIST_NAME.search(str(nodes[idx].get("name", "")).lower()))
    )

    bones: list[dict[str, Any]] = []
    worlds: list[list[float]] = []
    for k in range(1, twist_count + 1):
        frac = k / float(twist_count + 1)
        translation = [origin[i] + offset[i] * frac for i in range(3)]
        bone: dict[str, Any] = {
            "name": _unique_twist_name(f"{chain.source_name}_twist_{k}", existing_names),
            "translation": translation,
            "rotation": list(rotation),
            "extras": {
                "vrm_convert_twist": {
                    "chain": chain.name,
                    "source_node": chain.source_node,
                    "end_node": chain.end_node,
                    "axial_fraction": frac,
                    "roll_source_node": chain.end_node,
                    "roll_weight": frac,
                    "roll_axis": roll_axis,
                    "roll_axis_vector": list(own_axis),
                    "axis_aligned": axis_aligned,
                }
            },
        }
        if emit_constraints:
            bone["extensions"] = {
                "VRMC_node_constraint": {
                    "specVersion": "1.0",
                    "constraint": {
                        "roll": {
                            "source": chain.end_node,
                            "rollAxis": roll_axis,
                            "weight": frac,
                        }
                    },
                }
            }
        bones.append(bone)
        worlds.append(_mat4_mul(world[parent], _mat4_from_trs(translation, rotation)))

    return _ChainPlan(
        chain=chain,
        parent_node=parent,
        helper_nodes=helpers,
        start=start,
        axis=_vec3_sub(end, start),
        bone_nodes=tuple(bones),
        bone_worlds=tuple(worlds),
        roll_axis=roll_axis,
        roll_axis_vector=direction,
        axis_aligned=axis_aligned,
        segment_length=length,
    )


def _driven_twist_bones(
    gltf: Mapping[str, Any], chain: _ResolvedChain, joints_in_use: set[int]
) -> list[int]:
    """Bones of this segment that already follow the end bone's rotation."""
    nodes = gltf["nodes"]
    in_end = {chain.end_node, *_descendants(nodes, chain.end_node)}
    return [
        idx
        for idx in sorted(_descendants(nodes, chain.source_node))
        if idx not in in_end
        and idx in joints_in_use
        and any(
            isinstance(spec, Mapping) and spec.get("source") in in_end
            for spec in _node_constraint(nodes[idx]).values()
        )
    ]


def _accessor(gltf: Mapping[str, Any], index: Any, label: str, *, types: Sequence[str]) -> Any:
    accessors = gltf.get("accessors")
    if not isinstance(accessors, list) or not _is_int(index) or not 0 <= index < len(accessors):
        raise BinaryDataError("invalid_accessor", f"{label} points to a missing accessor.")
    if accessors[index].get("type") not in types:
        raise BinaryDataError("invalid_accessor", f"{label} has an unexpected type.")
    return accessors[index]


def _read_inverse_bind_matrices(
    gltf: Mapping[str, Any], buffers: GltfBuffers, skin_index: int
) -> list[Sequence[float]]:
    skin = gltf["skins"][skin_index]
    if skin.get("inverseBindMatrices") is None:
        return [_mat4_identity() for _ in skin["joints"]]
    label = f"skins[{skin_index}].inverseBindMatrices"
    accessor = _accessor(gltf, skin["inverseBindMatrices"], label, types=("MAT4",))
    rows = read_accessor_rows(accessor, buffers, label)
    if len(rows) < len(skin["joints"]) or accessor["componentType"] != COMPONENT_FLOAT:
        raise BinaryDataError("invalid_accessor", f"{label} does not fit the joints.")
    return list(rows[: len(skin["joints"])])


def _chains_in_skin(
    joints: Sequence[int],
    ibms: Sequence[Sequence[float]],
    world: Sequence[Sequence[float]],
    plans: Sequence[_ChainPlan],
) -> list[_ChainInSkin]:
    """Find each chain's joints in a skin, with the vertex -> axial position map.

    Weights may move between two bones only if both put a vertex at the same
    place in the rest pose. A bone that does not is left alone.
    """
    lookup: dict[int, int] = {}
    for j_idx, node_idx in enumerate(joints):
        lookup.setdefault(node_idx, j_idx)

    def same(a: Sequence[float], b: Sequence[float]) -> bool:
        return all(abs(x - y) <= _REST_MATRIX_EPSILON for x, y in zip(a, b))

    found: list[_ChainInSkin] = []
    for plan_index, plan in enumerate(plans):
        members = [n for n in (plan.chain.source_node, *plan.helper_nodes) if n in lookup]
        if not members:
            continue
        matrix = _mat4_mul(world[members[0]], ibms[lookup[members[0]]])
        axis, start = plan.axis, plan.start
        scale = 1.0 / _vec3_dot(axis, axis)
        projection = (
            *(_vec3_dot(axis, matrix[c * 4 : c * 4 + 3]) * scale for c in range(3)),
            _vec3_dot(axis, _vec3_sub(matrix[12:15], start)) * scale,
        )
        pool = {
            lookup[n]: projection
            for n in members
            if same(matrix, _mat4_mul(world[n], ibms[lookup[n]]))
        }
        end_joint = lookup.get(plan.chain.end_node)
        if end_joint is not None and not same(
            matrix, _mat4_mul(world[plan.chain.end_node], ibms[end_joint])
        ):
            end_joint = None
        found.append(_ChainInSkin(plan_index, pool, end_joint, matrix))
    return found


def _redistribute(
    positions: Sequence[Sequence[float]],
    joint_rows: Sequence[tuple[int, ...]],
    weight_rows: Sequence[tuple[Any, ...]],
    chains: Sequence[_ChainInSkin],
    *,
    position_scale: float,
    whole_numbers: bool,
    twist_count: int,
    interpolation: str,
) -> tuple[dict[int, list[tuple[int, Any]]], dict[int, int], int]:
    """Return ``(changes, vertices per plan, vertices without a free slot)``.

    ``changes`` maps a vertex to its new ``(joint, weight)`` pairs. A new bone
    is written as ``-(plan_index * MAX_TWIST_COUNT + k + 1)``. Every vertex keeps
    its exact weight sum, and influences of other bones are never touched.

    The end bone never gets more weight than it had, so bending the wrist looks
    as before. Weight it had further up the segment goes to the twist bones.
    """
    changes: dict[int, list[tuple[int, Any]]] = {}
    per_plan: dict[int, int] = {}
    without_slot = 0
    watched = {joint: entry for entry in chains for joint in entry.pool}
    watched_set = frozenset(watched)
    last = twist_count / (twist_count + 1.0)

    for v_idx, row in enumerate(joint_rows):
        if watched_set.isdisjoint(row):
            continue
        merged: dict[int, Any] = {}
        for joint, weight in zip(row, weight_rows[v_idx]):
            if weight > _WEIGHT_EPSILON:
                merged[joint] = merged.get(joint, 0) + weight
        touched: list[_ChainInSkin] = []
        for joint in merged:
            entry = watched.get(joint)
            if entry is not None and entry not in touched:
                touched.append(entry)
        modified = False
        for entry in touched:
            pool = {j: merged[j] for j in entry.pool if j in merged}
            main = max(pool, key=pool.__getitem__)
            cx, cy, cz, c0 = entry.pool[main]
            x, y, z = positions[v_idx]
            t = (cx * x + cy * y + cz * z) * position_scale + c0
            if t <= _AXIAL_BOUNDARY_EPS:
                continue
            for joint in pool:
                del merged[joint]
            end_weight = merged.pop(entry.end_joint, 0) if entry.end_joint is not None else 0
            total = sum(pool.values()) + end_weight
            first_new = -(entry.plan_index * MAX_TWIST_COUNT + 1)
            if t < last:
                position = t * (twist_count + 1)
                k = min(int(position), twist_count - 1)
                high = _blend_factor(position - k, interpolation) * total
                if whole_numbers:
                    high = int(high + 0.5)
                parts = [(main if k == 0 else first_new - (k - 1), total - high), (first_new - k, high)]
                if len(merged) + 2 > len(row) and high and total - high:
                    # No free slot: use the nearer bone instead of dropping another one.
                    parts = [(max(parts, key=lambda part: part[1])[0], total)]
                    without_slot += 1
            else:
                kept = _blend_factor((t - last) / (1.0 - last), interpolation) * total
                if whole_numbers:
                    kept = int(kept + 0.5)
                kept = min(kept, end_weight)
                parts = [(first_new - (twist_count - 1), total - kept), (entry.end_joint, kept)]
            for joint, weight in parts:
                if weight > _WEIGHT_EPSILON:
                    merged[joint] = merged.get(joint, 0) + weight
            modified = True
            per_plan[entry.plan_index] = per_plan.get(entry.plan_index, 0) + 1
        if modified:
            changes[v_idx] = sorted(merged.items(), key=lambda item: -item[1])
    return changes, per_plan, without_slot


def _read_vertex_group(
    gltf: Mapping[str, Any],
    buffers: GltfBuffers,
    skin_index: int,
    attributes: Mapping[str, Any],
    label: str,
) -> tuple[_VertexGroup, list[tuple[Any, ...]], float]:
    """Read a primitive's vertices as ``(group, positions, position scale)``."""
    position = _accessor(gltf, attributes["POSITION"], f"{label}.POSITION", types=("VEC3",))
    positions = read_accessor_rows(position, buffers, f"{label}.POSITION")
    scale = 1.0
    if position.get("normalized"):
        scale = 1.0 / {5120: 127, 5121: 255, 5122: 32767, 5123: 65535}[position["componentType"]]

    rows: dict[str, list[tuple[Any, ...]]] = {"JOINTS": [], "WEIGHTS": []}
    used: dict[str, list[int]] = {"JOINTS": [], "WEIGHTS": []}
    weight_types = set()
    set_index = 0
    while f"JOINTS_{set_index}" in attributes and f"WEIGHTS_{set_index}" in attributes:
        for name in rows:
            where = f"{label}.{name}_{set_index}"
            index = attributes[f"{name}_{set_index}"]
            accessor = _accessor(gltf, index, where, types=("VEC4",))
            ctype = accessor.get("componentType")
            allowed = (COMPONENT_UNSIGNED_BYTE, COMPONENT_UNSIGNED_SHORT)
            if name == "WEIGHTS":
                weight_types.add(ctype)
                allowed = (*allowed, COMPONENT_FLOAT)
            part = read_accessor_rows(accessor, buffers, where)
            if ctype not in allowed or len(part) != len(positions) or len(weight_types) > 1:
                raise BinaryDataError("invalid_accessor", f"{where} has an unexpected layout.")
            rows[name] = [a + b for a, b in zip(rows[name], part)] if set_index else part
            used[name].append(index)
        set_index += 1

    joint_count = len(gltf["skins"][skin_index]["joints"])
    if any(
        j >= joint_count and w > 0
        for joints, weights in zip(rows["JOINTS"], rows["WEIGHTS"])
        if max(joints) >= joint_count
        for j, w in zip(joints, weights)
    ):
        raise BinaryDataError("invalid_accessor", f"{label} uses a joint that the skin does not have.")
    group = _VertexGroup(
        skin_index, [], used["JOINTS"], used["WEIGHTS"], rows["JOINTS"], rows["WEIGHTS"], {}
    )
    return group, positions, scale


def _accessor_users(gltf: Mapping[str, Any]) -> dict[int, set[Any]]:
    users: dict[int, set[Any]] = {}

    def add(index: Any, user: Any) -> None:
        if _is_int(index):
            users.setdefault(index, set()).add(user)

    for m_idx, mesh in enumerate(gltf["meshes"]):
        for p_idx, prim in enumerate(_dicts(mesh.get("primitives"))):
            add(prim.get("indices"), "indices")
            for name, index in (prim.get("attributes") or {}).items():
                add(index, (m_idx, p_idx, name))
            for target in _dicts(prim.get("targets")):
                for index in target.values():
                    add(index, "morph")
    for s_idx, skin in enumerate(gltf["skins"]):
        add(skin.get("inverseBindMatrices"), ("skin", s_idx))
    for animation in _dicts(gltf.get("animations")):
        for sampler in _dicts(animation.get("samplers")):
            add(sampler.get("input"), "animation")
            add(sampler.get("output"), "animation")
    return users


def _shares_bytes(gltf: Mapping[str, Any], index: int) -> bool:
    """Whether another accessor covers the same bytes (interleaving is fine)."""
    views = gltf["bufferViews"]

    def span(accessor: Mapping[str, Any]) -> tuple[Any, int, int, int, int]:
        view = views[accessor["bufferView"]]
        start = (view.get("byteOffset") or 0) + (accessor.get("byteOffset") or 0)
        size = _COMPONENT_STRUCT_FMT[accessor["componentType"]][1] * _ACCESSOR_TYPE_COUNTS[accessor["type"]]
        stride = view.get("byteStride") or size
        return view.get("buffer"), start, start + stride * (accessor["count"] - 1) + size, stride, size

    buffer, start, end, stride, size = span(gltf["accessors"][index])
    for other_index, other in enumerate(gltf["accessors"]):
        if other_index == index or other.get("bufferView") is None or not other.get("count"):
            continue
        o_buffer, o_start, o_end, o_stride, o_size = span(other)
        if o_buffer != buffer or o_start >= end or o_end <= start:
            continue
        gap = (o_start - start) % stride
        if o_stride != stride or gap < size or gap + o_size > stride:
            return True
    return False


def _store_accessor(
    gltf: dict[str, Any],
    buffers: GltfBuffers,
    index: int | None,
    raw: bytes,
    meta: dict[str, Any],
    *,
    replace: bool,
    target: int | None = None,
) -> int:
    """Append ``raw`` as an accessor; ``replace`` reuses the entry of ``index``."""
    accessor = {"bufferView": buffers.append(raw), **meta}
    if target is not None:
        gltf["bufferViews"][accessor["bufferView"]]["target"] = target
    if index is not None and "name" in gltf["accessors"][index]:
        accessor["name"] = gltf["accessors"][index]["name"]
    if replace and index is not None:
        gltf["accessors"][index] = accessor
        return index
    gltf["accessors"].append(accessor)
    return len(gltf["accessors"]) - 1


def _write_vertex_group(
    gltf: dict[str, Any],
    buffers: GltfBuffers,
    group: _VertexGroup,
    new_joints: Mapping[int, int],
    users: Mapping[int, set[Any]],
) -> float:
    """Store the changed vertices and return the largest weight sum error.

    Only the changed vertices are overwritten when nothing else uses the data;
    otherwise the primitives of this group get their own copy.
    """
    slots = len(group.joint_rows[0])
    zero = 0 if isinstance(group.weight_rows[0][0], int) else 0.0
    joints_out: dict[int, list[int]] = {}
    weights_out: dict[int, list[Any]] = {}
    for v_idx, pairs in group.changes.items():
        fill = slots - len(pairs)
        joints_out[v_idx] = [new_joints[j] if j < 0 else j for j, _ in pairs] + [0] * fill
        weights_out[v_idx] = [w for _, w in pairs] + [zero] * fill

    largest_error = 0.0
    for name, indices, rows, changed in (
        ("JOINTS", group.joint_accessors, group.joint_rows, joints_out),
        ("WEIGHTS", group.weight_accessors, group.weight_rows, weights_out),
    ):
        for set_index, index in enumerate(indices):
            accessor = gltf["accessors"][index]
            ctype = accessor["componentType"]
            part = slice(set_index * 4, set_index * 4 + 4)
            wide = name == "JOINTS" and max(max(row) for row in changed.values()) > 255
            if wide:
                ctype = COMPONENT_UNSIGNED_SHORT
            packer = struct.Struct("<4" + _COMPONENT_STRUCT_FMT[ctype][0])
            attribute = f"{name}_{set_index}"
            own = users[index] == {(m, p, attribute) for m, p in group.primitives}
            if (
                own
                and ctype == accessor["componentType"]
                and accessor.get("sparse") is None
                and accessor.get("bufferView") is not None
                and not _shares_bytes(gltf, index)
            ):
                buffer, start, stride = buffers.view(
                    accessor["bufferView"], accessor.get("byteOffset"), packer.size, accessor["count"]
                )
                data = buffers.writable(buffer)
                for v_idx, row in changed.items():
                    packer.pack_into(data, start + v_idx * stride, *row[part])
                accessor.pop("min", None)
                accessor.pop("max", None)
                continue
            raw = b"".join(
                packer.pack(*changed.get(v_idx, row)[part]) for v_idx, row in enumerate(rows)
            )
            meta = {"componentType": ctype, "count": len(rows), "type": "VEC4"}
            if accessor.get("normalized"):
                meta["normalized"] = True
            new_index = _store_accessor(gltf, buffers, index, raw, meta, replace=own, target=34962)
            for m_idx, p_idx in group.primitives:
                gltf["meshes"][m_idx]["primitives"][p_idx]["attributes"][attribute] = new_index

    full = {COMPONENT_UNSIGNED_BYTE: 255, COMPONENT_UNSIGNED_SHORT: 65535}.get(
        gltf["accessors"][group.weight_accessors[0]]["componentType"], 1.0
    )
    for v_idx, row in weights_out.items():
        error = abs(sum(row) - sum(group.weight_rows[v_idx])) / full
        largest_error = max(largest_error, error)
    return largest_error


def generate_twist_bones(
    gltf: dict[str, Any],
    *,
    chains: Sequence[str | ChainSpec] = DEFAULT_CHAINS,
    twist_count: int = DEFAULT_TWIST_COUNT,
    skin_index: int | None = None,
    emit_constraints: bool = True,
    interpolation: str = DEFAULT_INTERPOLATION,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """``generate_twist_bones_with_bin`` for a glTF whose buffers are data URIs."""
    result, _, report = generate_twist_bones_with_bin(
        gltf,
        None,
        chains=chains,
        twist_count=twist_count,
        skin_index=skin_index,
        emit_constraints=emit_constraints,
        interpolation=interpolation,
    )
    return result, report


def generate_twist_bones_with_bin(
    gltf: dict[str, Any],
    bin_chunk: bytes | None,
    *,
    chains: Sequence[str | ChainSpec] = DEFAULT_CHAINS,
    twist_count: int = DEFAULT_TWIST_COUNT,
    skin_index: int | None = None,
    emit_constraints: bool = True,
    interpolation: str = DEFAULT_INTERPOLATION,
) -> tuple[dict[str, Any], bytes | None, dict[str, Any]]:
    """Add twist bones to the target chains and move skin weights onto them.

    ``bin_chunk`` is the GLB BIN chunk. Without ``skin_index``, every skin that
    a mesh uses and that lists a target chain is handled.

    Returns ``(gltf, bin_chunk, report)`` and never modifies its arguments. Bones
    are added only for a chain that gets skin weights: a bone without weights
    changes nothing. When there is none, the inputs come back as they are and
    ``report["not_applied"]`` says why.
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
    main_skin = _select_skin_index(gltf, chains) if skin_index is None else skin_index
    if not _is_int(main_skin) or not (0 <= main_skin < len(skins)):
        raise TwistInputError(
            f"Invalid skin_index {main_skin!r}; glTF has {len(skins)} skin(s)."
        )
    nodes = gltf["nodes"]
    joints_of_skin: list[list[int]] = []
    for s_idx, skin in enumerate(skins):
        joints = skin.get("joints") if isinstance(skin, Mapping) else None
        problem = None
        if not isinstance(joints, list) or not joints:
            problem = f"skins[{s_idx}].joints is missing or empty."
        else:
            for j_pos, j_node in enumerate(joints):
                if not _is_int(j_node) or not (0 <= j_node < len(nodes)):
                    problem = f"skins[{s_idx}].joints[{j_pos}] = {j_node!r} is out of range."
                    break
        if problem and s_idx == main_skin:
            raise TwistInputError(f"Invalid glTF input: {problem}")
        joints_of_skin.append([] if problem else joints)

    parent_map = _build_parent_map(nodes)
    world = _compute_world_matrices(nodes, parent_map)
    _reject_external_buffers(gltf)

    joints_in_use = {joint for joints in joints_of_skin for joint in joints}
    resolved_chains = _resolve_target_chains(
        gltf,
        chains,
        joints_of_skin[main_skin],
        parent_map,
        frozenset(joints_in_use) if skin_index is None else frozenset(),
    )

    skins_of_mesh: dict[int, set[int | None]] = {}
    for n_idx, node in enumerate(nodes):
        if node.get("mesh") is None and node.get("skin") is None:
            continue
        m_idx = node.get("mesh")
        if not _is_int(m_idx) or not (0 <= m_idx < len(gltf["meshes"])):
            if node.get("skin") != main_skin:
                continue
            raise TwistInputError(
                f"Invalid glTF input: nodes[{n_idx}] has an invalid mesh index {m_idx!r}."
            )
        skins_of_mesh.setdefault(m_idx, set()).add(node.get("skin"))
    if not any(main_skin in used for used in skins_of_mesh.values()):
        raise TwistInputError(
            f"Invalid glTF input: no node references skin {main_skin} together with a mesh."
        )

    skipped: list[dict[str, Any]] = []
    moving = _self_moving_nodes(gltf)
    names = {str(n["name"]) for n in nodes if isinstance(n.get("name"), str)}
    plans: list[_ChainPlan] = []
    for chain in resolved_chains:
        existing = _driven_twist_bones(gltf, chain, joints_in_use)
        if existing:
            listed = ", ".join(str(nodes[i].get("name") or f"node_{i}") for i in existing)
            skipped.append(
                {
                    "chain": chain.name,
                    "reason": "already_has_twist_bones",
                    "detail": f"These bones already follow {chain.end_name}: {listed}.",
                }
            )
            continue
        plans.append(
            _plan_chain(
                gltf,
                chain,
                parent_map,
                world,
                moving,
                twist_count=twist_count,
                emit_constraints=emit_constraints,
                existing_names=names,
            )
        )

    # 1. Work out the new weights. Nothing is written yet.
    result = copy.deepcopy(gltf)
    buffers = GltfBuffers(result, bin_chunk)
    groups: dict[Any, _VertexGroup] = {}
    unreadable: dict[str, dict[str, Any]] = {}
    ibms_of_skin: dict[int, list[Sequence[float]]] = {}
    chains_of_skin: dict[int, list[_ChainInSkin]] = {}
    vertices_of_plan: dict[int, int] = {}
    plans_of_skin: dict[int, set[int]] = {}
    per_primitive: list[dict[str, Any]] = []
    inspected = without_slot = 0

    def cannot_read(exc: BinaryDataError, mesh_index: int, primitive_index: int) -> None:
        entry = unreadable.setdefault(
            exc.reason, {"reason": exc.reason, "detail": exc.detail, "primitives": []}
        )
        entry["primitives"].append(
            {"mesh_index": mesh_index, "primitive_index": primitive_index}
        )

    wanted_nodes = {n for p in plans for n in (p.chain.source_node, *p.helper_nodes)}
    for m_idx, used_by in skins_of_mesh.items():
        targets = [
            s
            for s in used_by
            if _is_int(s) and 0 <= s < len(skins) and wanted_nodes.intersection(joints_of_skin[s])
            and skin_index in (None, s)
        ]
        if not targets:
            continue
        s_idx = targets[0]
        for p_idx, prim in enumerate(_dicts(result["meshes"][m_idx].get("primitives"))):
            attributes = prim.get("attributes")
            if not isinstance(attributes, Mapping) or not all(
                name in attributes for name in ("POSITION", "JOINTS_0", "WEIGHTS_0")
            ):
                continue
            try:
                if len(used_by) > 1:
                    raise BinaryDataError(
                        "mesh_shared_by_skins", f"meshes[{m_idx}] is used with several skins."
                    )
                if "KHR_draco_mesh_compression" in (prim.get("extensions") or {}):
                    raise BinaryDataError(
                        "unsupported_extension", "The mesh is compressed with KHR_draco_mesh_compression."
                    )
                key = (s_idx, *sorted((n, i) for n, i in attributes.items()
                                      if n == "POSITION" or n.startswith(("JOINTS_", "WEIGHTS_"))))
                if key in groups:
                    groups[key].primitives.append((m_idx, p_idx))
                    continue
                if s_idx not in chains_of_skin:
                    ibms_of_skin[s_idx] = _read_inverse_bind_matrices(result, buffers, s_idx)
                    chains_of_skin[s_idx] = _chains_in_skin(
                        skins[s_idx]["joints"], ibms_of_skin[s_idx], world, plans
                    )
                label = f"meshes[{m_idx}].primitives[{p_idx}]"
                group, positions, scale = _read_vertex_group(result, buffers, s_idx, attributes, label)
            except BinaryDataError as exc:
                cannot_read(exc, m_idx, p_idx)
                continue
            group.primitives.append((m_idx, p_idx))
            group.changes, per_plan, blocked = _redistribute(
                positions,
                group.joint_rows,
                group.weight_rows,
                chains_of_skin[s_idx],
                position_scale=scale,
                whole_numbers=bool(group.weight_rows) and isinstance(group.weight_rows[0][0], int),
                twist_count=twist_count,
                interpolation=interpolation,
            )
            groups[key] = group
            inspected += len(positions)
            without_slot += blocked
            for plan_index, count in per_plan.items():
                vertices_of_plan[plan_index] = vertices_of_plan.get(plan_index, 0) + count
                plans_of_skin.setdefault(s_idx, set()).add(plan_index)
            per_primitive.append(
                {
                    "mesh_index": m_idx,
                    "primitive_index": p_idx,
                    "total_vertices": len(positions),
                    "redistributed_vertices": len(group.changes),
                    "untouched_vertices": len(positions) - len(group.changes),
                    "truncated_to_4_influences": blocked,
                }
            )
    skipped.extend(unreadable.values())
    for plan_index, plan in enumerate(plans):
        if plan_index not in vertices_of_plan and not unreadable:
            skipped.append(
                {
                    "chain": plan.chain.name,
                    "reason": "no_vertices_to_redistribute",
                    "detail": f"No vertex along {plan.chain.source_name} -> {plan.chain.end_name} "
                    "follows this part.",
                }
            )
    if not vertices_of_plan:
        return gltf, bin_chunk, _not_applied_report(skipped[0]["reason"], skipped[0]["detail"], skipped)

    # 2. Add the bones, then the joints and weights that use them.
    chains_report: list[dict[str, Any]] = []
    added_bones: list[dict[str, Any]] = []
    roll_drives: list[dict[str, Any]] = []
    node_of_bone: dict[int, int] = {}
    main_joint_of_bone: dict[int, int] = {}
    main_result_skin = main_skin if main_skin in plans_of_skin else min(plans_of_skin)
    users = _accessor_users(result)
    skins_report: list[dict[str, Any]] = []

    for plan_index in sorted(vertices_of_plan):
        plan = plans[plan_index]
        siblings = result["nodes"][plan.parent_node].setdefault("children", [])
        for k, bone in enumerate(plan.bone_nodes):
            node_of_bone[-(plan_index * MAX_TWIST_COUNT + k + 1)] = len(result["nodes"])
            siblings.append(len(result["nodes"]))
            result["nodes"].append(bone)

    largest_error = 0.0
    for s_idx in sorted(plans_of_skin):
        skin = result["skins"][s_idx]
        ibms = list(ibms_of_skin[s_idx])
        joint_of_bone: dict[int, int] = {}
        for entry in chains_of_skin[s_idx]:
            if entry.plan_index not in plans_of_skin[s_idx]:
                continue
            for k, bone_world in enumerate(plans[entry.plan_index].bone_worlds):
                bone_key = -(entry.plan_index * MAX_TWIST_COUNT + k + 1)
                joint_of_bone[bone_key] = len(skin["joints"])
                skin["joints"].append(node_of_bone[bone_key])
                ibms.append(_mat4_mul(_mat4_invert(bone_world), entry.skin_matrix))
        if len(skin["joints"]) > 65535:
            raise TwistInputError(
                f"Skin joint count ({len(skin['joints'])}) exceeds glTF UNSIGNED_SHORT limit (65535)."
            )
        old = skin.get("inverseBindMatrices")
        skin["inverseBindMatrices"] = _store_accessor(
            result,
            buffers,
            old,
            b"".join(struct.pack("<16f", *matrix) for matrix in ibms),
            {"componentType": COMPONENT_FLOAT, "count": len(ibms), "type": "MAT4"},
            replace=old is not None and users[old] == {("skin", s_idx)},
        )
        redistributed = 0
        for group in groups.values():
            if group.skin == s_idx and group.changes:
                redistributed += len(group.changes)
                largest_error = max(
                    largest_error,
                    _write_vertex_group(result, buffers, group, joint_of_bone, users),
                )
        if s_idx == main_result_skin:
            main_joint_of_bone = joint_of_bone
        skins_report.append(
            {
                "skin_index": s_idx,
                "joint_count_before": len(skins[s_idx]["joints"]),
                "joint_count_after": len(skin["joints"]),
                "redistributed_vertices": redistributed,
            }
        )
    out_bin = buffers.commit()

    if emit_constraints:
        ext_used = result.setdefault("extensionsUsed", [])
        if not isinstance(ext_used, list):
            raise TwistInputError("Invalid glTF input: 'extensionsUsed' must be a list.")
        if "VRMC_node_constraint" not in ext_used:
            ext_used.append("VRMC_node_constraint")

    for plan_index in sorted(vertices_of_plan):
        plan = plans[plan_index]
        chain = plan.chain
        chains_report.append(
            {
                "name": chain.name,
                "source_node_index": chain.source_node,
                "source_name": chain.source_name,
                "end_node_index": chain.end_node,
                "end_name": chain.end_name,
                "matched_by": chain.matched_by,
                "segment_length": plan.segment_length,
                "roll_axis": plan.roll_axis,
                "roll_axis_vector": list(plan.roll_axis_vector),
                "axis_aligned": plan.axis_aligned,
                "added_bones": [bone["name"] for bone in plan.bone_nodes],
                "existing_twist_bones": [
                    str(nodes[n].get("name") or f"node_{n}")
                    for n in plan.helper_nodes
                    if n in joints_in_use
                ],
                "redistributed_vertices": vertices_of_plan[plan_index],
            }
        )
        for k, bone in enumerate(plan.bone_nodes):
            bone_key = -(plan_index * MAX_TWIST_COUNT + k + 1)
            frac = (k + 1) / float(twist_count + 1)
            added_bones.append(
                {
                    "chain": chain.name,
                    "name": bone["name"],
                    "node_index": node_of_bone[bone_key],
                    "joint_index": main_joint_of_bone.get(bone_key),
                    "parent_node_index": plan.parent_node,
                    "parent_name": str(nodes[plan.parent_node].get("name") or f"node_{plan.parent_node}"),
                    "axial_fraction": frac,
                    "translation": list(bone["translation"]),
                    "rotation": list(bone["rotation"]),
                }
            )
            roll_drives.append(
                {
                    "chain": chain.name,
                    "target_node_index": node_of_bone[bone_key],
                    "target_name": bone["name"],
                    "roll_source_node_index": chain.end_node,
                    "roll_source_name": chain.end_name,
                    "roll_weight": frac,
                    "roll_axis": plan.roll_axis,
                    "roll_axis_vector": list(plan.roll_axis_vector),
                    "axis_aligned": plan.axis_aligned,
                    "vrmc_node_constraint_emitted": emit_constraints,
                }
            )

    total_redistributed = sum(entry["redistributed_vertices"] for entry in skins_report)
    main_report = next(e for e in skins_report if e["skin_index"] == main_result_skin)
    report: dict[str, Any] = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "skin_index": main_result_skin,
        "twist_count_per_chain": twist_count,
        "interpolation": interpolation,
        "emit_constraints": emit_constraints,
        "chains": chains_report,
        "added_bones": added_bones,
        "roll_drives": roll_drives,
        "skins": skins_report,
        "skipped": skipped,
        "weight_redistribution": {
            "total_vertices_inspected": inspected,
            "redistributed_vertices": total_redistributed,
            "untouched_vertices": inspected - total_redistributed,
            "truncated_to_4_influences": without_slot,
            "max_weight_sum_error": largest_error,
            "per_primitive": per_primitive,
        },
        "summary": {
            "chains_processed": len(chains_report),
            "bones_added": len(added_bones),
            "constraints_emitted": len(roll_drives) if emit_constraints else 0,
            "redistributed_vertices": total_redistributed,
            "untouched_vertices": inspected - total_redistributed,
            "joint_count_before": main_report["joint_count_before"],
            "joint_count_after": main_report["joint_count_after"],
        },
    }
    extensions = gltf.get("extensions")
    if emit_constraints and isinstance(extensions, Mapping) and "VRMC_vrm" not in extensions and "VRM" in extensions:
        report["vrm0_note"] = (
            "VRM 0.x itself has no node constraints. Apps that do not read "
            "VRMC_node_constraint keep the new bones still, and the model looks as before."
        )
    return result, out_bin, report


def _not_applied_report(
    reason: str, detail: str, skipped: Sequence[Mapping[str, Any]] = ()
) -> dict[str, Any]:
    """Report for a model that was left as it is."""
    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "not_applied": {"reason": reason, "detail": detail},
        "chains": [],
        "added_bones": [],
        "roll_drives": [],
        "skipped": [dict(entry) for entry in skipped],
        "summary": {
            "chains_processed": 0,
            "bones_added": 0,
            "constraints_emitted": 0,
            "redistributed_vertices": 0,
            "untouched_vertices": 0,
            "joint_count_before": 0,
            "joint_count_after": 0,
            "not_applied": reason,
        },
    }


def build_not_applied_report(error: ChainNotFoundError) -> dict[str, Any]:
    """Report for a model that has no usable target chain, so nothing was added."""
    return _not_applied_report("target_chain_not_found", str(error))

# ---------------------------------------------------------------------------
# LBS evaluation & cross-section collapse measurement (for verification)
# ---------------------------------------------------------------------------


def _delta_in_other_node(
    delta: Sequence[float], source: Mapping[str, Any], target: Mapping[str, Any]
) -> tuple[float, float, float, float]:
    """Express a rotation given in ``source``'s rest frame in ``target``'s rest frame."""

    def conjugate(q: Sequence[float]) -> tuple[float, float, float, float]:
        return (-q[0], -q[1], -q[2], q[3])

    rest_s = _quat_normalize(source.get("rotation") or (0.0, 0.0, 0.0, 1.0))
    rest_t = _quat_normalize(target.get("rotation") or (0.0, 0.0, 0.0, 1.0))
    between = _quat_mul(conjugate(rest_t), rest_s)
    return _quat_mul(_quat_mul(between, delta), conjugate(between))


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
                    src_delta = _delta_in_other_node(src_delta, nodes[src_node], node)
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
                        src_delta = _delta_in_other_node(src_delta, nodes[src_node], node)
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

        converted_gltf, out_bin, raw_report = generate_twist_bones_with_bin(
            glb_doc.gltf,
            glb_doc.bin_chunk,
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
            out_glb_bytes = glb_io.build_glb(converted_gltf, out_bin)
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
        help="Index of the glTF skin to convert (default: every skin that has the chain).",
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
    if "not_applied" in report:
        print(f"Left unchanged: {report['not_applied']['detail']}")
    print(f"Converted JSON: {out_path}")
    print(f"Diff report:    {rep_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
