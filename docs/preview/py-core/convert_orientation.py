"""Turn a whole glTF model by 180 degrees around the Y axis (VRM 0.x <-> 1.0).

VRM 0.x avatars face -Z in glTF space and VRM 1.0 avatars face +Z, so a version
conversion has to turn the model itself, not only the vectors kept in the VRM
extensions. This is what UniVRM's 0.x -> 1.0 migration does (``MigrationVrm``
reads the model with ``Coordinates.Vrm0`` and writes it with
``Coordinates.Vrm1``; ``RotateY180`` states the rule ``x, y, z => -x, y, -z``).

With ``R = diag(-1, 1, -1)`` every local transform ``M`` becomes ``R M R`` and
every point or direction ``v`` becomes ``R v``. Each world transform then also
becomes ``R W R``, so the posed model is exactly the old one seen after a
half turn: shape, left/right assignment, bone names, indices and weights stay.

Turned data:
- nodes: translation, rotation, matrix (scale is unchanged by ``R S R``)
- meshes: POSITION, NORMAL, TANGENT and the same morph target attributes
- skins: inverse bind matrices
- animations: translation and rotation outputs
- ``VRMC_node_constraint`` aim axes, and the twist axis Himorogi keeps in extras
- cameras and lights: moved to a child node, because they look down a fixed axis

Negating a component is exact, so nothing is re-quantized or rounded.
Only data that cannot be negated in place (unsigned quantized values, or an
accessor that is also used for something else) is written to a new accessor.

If the bytes of a needed accessor are out of reach, nothing is changed and the
returned record says why. Standard library only; no network access.
"""

from __future__ import annotations

import base64
import binascii
import copy
import struct
from collections.abc import Mapping
from typing import Any

STATUS_ROTATED = "rotated"
STATUS_NOT_ROTATED = "not_rotated"

_FLIPPED_AXES = (0, 2)
_VECTOR_ATTRIBUTES = ("POSITION", "NORMAL", "TANGENT")
_AIM_AXIS_FLIP = {
    "PositiveX": "NegativeX",
    "NegativeX": "PositiveX",
    "PositiveZ": "NegativeZ",
    "NegativeZ": "PositiveZ",
}

# These store geometry, or point at it, in a form this module does not read.
_UNSUPPORTED_EXTENSIONS = (
    "KHR_draco_mesh_compression",
    "EXT_meshopt_compression",
    "KHR_meshopt_compression",
    "EXT_mesh_gpu_instancing",
    "KHR_animation_pointer",
)

_COMPRESSED_VIEW_EXTENSIONS = ("EXT_meshopt_compression", "KHR_meshopt_compression")

_BYTE, _UBYTE, _SHORT, _USHORT, _UINT, _FLOAT = 5120, 5121, 5122, 5123, 5125, 5126
_COMPONENT = {
    _BYTE: ("b", 1, 127.0),
    _UBYTE: ("B", 1, 255.0),
    _SHORT: ("h", 2, 32767.0),
    _USHORT: ("H", 2, 65535.0),
    _UINT: ("I", 4, 4294967295.0),
    _FLOAT: ("f", 4, 1.0),
}
_TYPE_SIZE = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4, "MAT4": 16}

# Component indices whose sign changes, per kind of data. A matrix element
# changes sign when exactly one of its row and column is X or Z.
_KIND_FLIPS = {
    "vector": _FLIPPED_AXES,
    "quaternion": _FLIPPED_AXES,
    "matrix": tuple(
        col * 4 + row
        for col in range(4)
        for row in range(4)
        if (row in _FLIPPED_AXES) != (col in _FLIPPED_AXES)
    ),
}
_KIND_TYPES = {
    "vector": ("VEC3", "VEC4"),
    "quaternion": ("VEC4",),
    "matrix": ("MAT4",),
}

_FLIP_FLOAT_SIGN = bytes(b ^ 0x80 for b in range(256))


class BinaryDataError(Exception):
    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


def _is_index(value: Any, length: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value < length


def _neg(value: Any) -> Any:
    """Negate a JSON number, keeping its type and never producing -0.0."""
    return 0 - value


def _items(value: Any) -> list[Any]:
    return [v for v in value if isinstance(v, Mapping)] if isinstance(value, list) else []


def _is_number_list(value: Any, length: int) -> bool:
    return (
        isinstance(value, list)
        and len(value) == length
        and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in value)
    )


class GltfBuffers:
    """Original bytes for reading, and the edited copy, of each glTF buffer.

    Every edit is computed from the original bytes, so accessors that share the
    same bytes cannot turn them twice.
    """

    def __init__(self, gltf: dict[str, Any], bin_chunk: bytes | None) -> None:
        self.gltf = gltf
        self.bin_chunk = bin_chunk
        self.original: dict[int, bytes] = {}
        self.edited: dict[int, bytearray] = {}

    def load(self, index: Any) -> int:
        buffers = self.gltf.get("buffers")
        if not isinstance(buffers, list) or not _is_index(index, len(buffers)):
            raise BinaryDataError("binary_data_unavailable", f"buffers[{index!r}] does not exist.")
        if index in self.original:
            return index
        uri = buffers[index].get("uri")
        if uri is None:
            if index != 0 or self.bin_chunk is None:
                raise BinaryDataError(
                    "binary_data_unavailable",
                    f"buffers[{index}] holds the mesh data, but only the glTF JSON was given.",
                )
            data = bytes(self.bin_chunk)
        elif isinstance(uri, str) and uri.startswith("data:") and ";base64," in uri:
            try:
                data = base64.b64decode(uri.split(",", 1)[1], validate=True)
            except (binascii.Error, ValueError) as exc:
                raise BinaryDataError(
                    "binary_data_unavailable", f"buffers[{index}].uri is not valid base64: {exc}"
                ) from exc
        else:
            raise BinaryDataError(
                "binary_data_unavailable", f"buffers[{index}] is stored in another file."
            )
        self.original[index] = data
        return index

    def view(self, view_index: Any, byte_offset: Any, elem_size: int, count: int) -> tuple[int, int, int]:
        """Return ``(buffer, start, stride)`` after checking the range."""
        views = self.gltf.get("bufferViews")
        if not isinstance(views, list) or not _is_index(view_index, len(views)):
            raise BinaryDataError("invalid_accessor", f"bufferViews[{view_index!r}] does not exist.")
        view = views[view_index]
        for name in _COMPRESSED_VIEW_EXTENSIONS:
            if name in (view.get("extensions") or {}):
                raise BinaryDataError(
                    "unsupported_extension", f"bufferViews[{view_index}] is compressed with {name}."
                )
        buffer = self.load(view.get("buffer"))
        start = (view.get("byteOffset") or 0) + (byte_offset or 0)
        stride = view.get("byteStride") or elem_size
        end = start + stride * (count - 1) + elem_size if count else start
        if start < 0 or stride < elem_size or end > len(self.original[buffer]):
            raise BinaryDataError(
                "invalid_accessor", f"bufferViews[{view_index}] is too short for its accessor."
            )
        return buffer, start, stride

    def writable(self, buffer: int) -> bytearray:
        if buffer not in self.edited:
            self.edited[buffer] = bytearray(self.original[buffer])
        return self.edited[buffer]

    def append(self, raw: bytes) -> int:
        """Append ``raw`` to the first buffer and return its new bufferView index."""
        buffer = self.load(0)
        out = self.writable(buffer)
        meta = self.gltf["buffers"][buffer]
        length = meta.get("byteLength", len(out))
        if len(self.original[buffer]) == len(out):
            del out[length:]  # GLB chunk padding
        out.extend(b"\x00" * (-len(out) % 4))
        offset = len(out)
        out.extend(raw)
        meta["byteLength"] = len(out)
        self.gltf["bufferViews"].append(
            {"buffer": buffer, "byteOffset": offset, "byteLength": len(raw)}
        )
        return len(self.gltf["bufferViews"]) - 1

    def commit(self) -> bytes | None:
        out_bin = self.bin_chunk
        for index, data in self.edited.items():
            meta = self.gltf["buffers"][index]
            if meta.get("uri") is None:
                out_bin = bytes(data)
            else:
                header = meta["uri"].split(",", 1)[0]
                meta["uri"] = f"{header},{base64.b64encode(bytes(data)).decode('ascii')}"
        return out_bin


def _layout(accessor: Mapping[str, Any], label: str) -> tuple[int, int, int, bool]:
    ctype, count = accessor.get("componentType"), accessor.get("count")
    size = _TYPE_SIZE.get(accessor.get("type"))
    if ctype not in _COMPONENT or size is None or not isinstance(count, int) or count < 0:
        raise BinaryDataError("invalid_accessor", f"{label} has an unknown layout.")
    return ctype, size, count, bool(accessor.get("normalized"))


def _data_blocks(
    accessor: Mapping[str, Any], buffers: GltfBuffers, label: str
) -> list[tuple[int, int, int, int]]:
    """Return ``(buffer, start, stride, count)`` for the base data and sparse values."""
    ctype, size, count, _ = _layout(accessor, label)
    elem_size = size * _COMPONENT[ctype][1]
    blocks = []
    if accessor.get("bufferView") is not None:
        blocks.append(
            (*buffers.view(accessor["bufferView"], accessor.get("byteOffset"), elem_size, count), count)
        )
    sparse = accessor.get("sparse")
    if isinstance(sparse, Mapping) and isinstance(sparse.get("values"), Mapping):
        values, n = sparse["values"], sparse.get("count")
        if not isinstance(n, int) or n < 0:
            raise BinaryDataError("invalid_accessor", f"{label}.sparse has no valid count.")
        blocks.append((*buffers.view(values.get("bufferView"), values.get("byteOffset"), elem_size, n), n))
    return blocks


def _component_slice(start: int, stride: int, count: int, offset: int) -> slice:
    return slice(start + offset, start + offset + stride * (count - 1) + 1, stride)


def _can_negate_in_place(
    accessor: Mapping[str, Any], buffers: GltfBuffers, flips: tuple[int, ...], label: str
) -> bool:
    ctype, _, _, normalized = _layout(accessor, label)
    if ctype == _FLOAT or (ctype in (_BYTE, _SHORT) and normalized):
        return True
    if ctype not in (_BYTE, _SHORT):
        return False
    # Plain signed integers: only the lowest value has no positive counterpart.
    fmt, csize, limit = _COMPONENT[ctype]
    for buffer, start, stride, count in _data_blocks(accessor, buffers, label):
        data = buffers.original[buffer]
        for i in range(count):
            for c in flips:
                if struct.unpack_from("<" + fmt, data, start + i * stride + c * csize)[0] < -limit:
                    return False
    return True


def _negate_in_place(
    accessor: dict[str, Any], buffers: GltfBuffers, flips: tuple[int, ...], label: str
) -> None:
    ctype, _, _, _ = _layout(accessor, label)
    fmt, csize, limit = _COMPONENT[ctype]
    for buffer, start, stride, count in _data_blocks(accessor, buffers, label):
        if not count:
            continue
        src, dst = buffers.original[buffer], buffers.writable(buffer)
        for c in flips:
            if ctype == _FLOAT:
                where = _component_slice(start, stride, count, c * csize + 3)
                signs = src[where]
                flipped = bytearray(signs.translate(_FLIP_FLOAT_SIGN))
                # Keep 0.0 as it is, so that turning twice gives the same bytes.
                i = signs.find(0)
                while i >= 0:
                    pos = start + i * stride + c * csize
                    if src[pos : pos + 4] == b"\x00\x00\x00\x00":
                        flipped[i] = 0
                    i = signs.find(0, i + 1)
                dst[where] = flipped
                continue
            for i in range(count):
                pos = start + i * stride + c * csize
                value = struct.unpack_from("<" + fmt, src, pos)[0]
                # -128 and -127 both mean -1.0 when normalized.
                struct.pack_into("<" + fmt, dst, pos, min(-value, int(limit)))
    _flip_bounds(accessor, flips, int(limit) if ctype != _FLOAT else None)


def _flip_bounds(accessor: dict[str, Any], flips: tuple[int, ...], limit: int | None) -> None:
    size = _TYPE_SIZE[accessor["type"]]
    low, high = accessor.get("min"), accessor.get("max")
    if not (_is_number_list(low, size) and _is_number_list(high, size)):
        # Optional, and a single bound cannot be turned without the other.
        accessor.pop("min", None)
        accessor.pop("max", None)
        return
    new_low, new_high = list(low), list(high)
    for c in flips:
        new_low[c], new_high[c] = _neg(high[c]), _neg(low[c])
        if limit is not None:
            new_high[c] = min(new_high[c], limit)
            new_low[c] = min(new_low[c], limit)
    accessor["min"], accessor["max"] = new_low, new_high


def read_accessor_rows(
    accessor: Mapping[str, Any], buffers: GltfBuffers, label: str
) -> list[tuple[Any, ...]]:
    """Return every element as stored (normalized integers stay integers), with sparse values applied."""
    ctype, size, count, _ = _layout(accessor, label)
    fmt = _COMPONENT[ctype][0]

    def read(block: tuple[int, int, int, int]) -> list[tuple[Any, ...]]:
        buffer, start, stride, n = block
        if not n:
            return []
        pad = stride - struct.calcsize(f"<{size}{fmt}")
        data = buffers.original[buffer][start : start + stride * n]
        data += b"\x00" * (stride * n - len(data))  # The last element may end without padding.
        return list(struct.iter_unpack(f"<{size}{fmt}{pad}x", data))

    blocks = _data_blocks(accessor, buffers, label)
    has_base = accessor.get("bufferView") is not None
    rows = read(blocks[0]) if has_base else [(0,) * size] * count
    if len(blocks) > int(has_base):
        indices = accessor["sparse"].get("indices")
        ifmt = _COMPONENT.get(indices.get("componentType")) if isinstance(indices, Mapping) else None
        if ifmt is None:
            raise BinaryDataError("invalid_accessor", f"{label}.sparse.indices is invalid.")
        values = read(blocks[-1])
        buffer, start, stride = buffers.view(
            indices.get("bufferView"), indices.get("byteOffset"), ifmt[1], len(values)
        )
        for i, row in enumerate(values):
            target = struct.unpack_from("<" + ifmt[0], buffers.original[buffer], start + i * stride)[0]
            if target >= count:
                raise BinaryDataError("invalid_accessor", f"{label}.sparse.indices is out of range.")
            rows[target] = row
    return rows


def _negated_copy(
    accessor: Mapping[str, Any], buffers: GltfBuffers, flips: tuple[int, ...], label: str
) -> int:
    """Store turned values as a new FLOAT accessor and return its index."""
    ctype, size, count, normalized = _layout(accessor, label)
    limit = _COMPONENT[ctype][2]
    rows = [
        [max(v / limit, -1.0) for v in row] if normalized else [float(v) for v in row]
        for row in read_accessor_rows(accessor, buffers, label)
    ]
    for row in rows:
        for c in flips:
            row[c] = _neg(row[c])
    raw = b"".join(struct.pack(f"<{size}f", *row) for row in rows)
    new: dict[str, Any] = {
        "bufferView": buffers.append(raw),
        "componentType": _FLOAT,
        "count": count,
        "type": accessor["type"],
    }
    if rows and ("min" in accessor or "max" in accessor):
        stored = list(struct.iter_unpack(f"<{size}f", raw))
        new["min"] = [min(col) for col in zip(*stored)]
        new["max"] = [max(col) for col in zip(*stored)]
    if "name" in accessor:
        new["name"] = accessor["name"]
    buffers.gltf["accessors"].append(new)
    return len(buffers.gltf["accessors"]) - 1


def _collect_accessor_uses(
    gltf: dict[str, Any],
) -> tuple[list[tuple[dict[str, Any], str, str]], set[int]]:
    """Return ``(container, key, kind)`` for data to turn, and accessors used as-is."""
    turn: list[tuple[dict[str, Any], str, str]] = []
    keep: set[int] = set()
    count = len(gltf.get("accessors") or [])

    def add(container: Any, key: str, kind: str | None) -> None:
        index = container.get(key)
        if not _is_index(index, count):
            return  # Dangling reference: nothing to turn. The verify stage reports it.
        if kind is None:
            keep.add(index)
        else:
            turn.append((container, key, kind))

    for mesh in _items(gltf.get("meshes")):
        for prim in _items(mesh.get("primitives")):
            add(prim, "indices", None)
            for attrs in [prim.get("attributes"), *_items(prim.get("targets"))]:
                if isinstance(attrs, Mapping):
                    for name in attrs:
                        add(attrs, name, "vector" if name in _VECTOR_ATTRIBUTES else None)
    for skin in _items(gltf.get("skins")):
        add(skin, "inverseBindMatrices", "matrix")
    for anim in _items(gltf.get("animations")):
        samplers = anim.get("samplers")
        paths: dict[int, set[str]] = {}
        for channel in _items(anim.get("channels")):
            target = channel.get("target")
            if isinstance(target, Mapping) and _is_index(channel.get("sampler"), len(samplers or [])):
                paths.setdefault(channel["sampler"], set()).add(str(target.get("path")))
        for index, sampler in enumerate(_items(samplers)):
            add(sampler, "input", None)
            used = paths.get(index, set())
            if len(used) > 1 and used & {"translation", "rotation"}:
                raise BinaryDataError(
                    "unsupported_animation", "One animation sampler drives different properties."
                )
            kind = {"translation": "vector", "rotation": "quaternion"}.get(next(iter(used), ""))
            add(sampler, "output", kind)
    return turn, keep


def _rotate_accessors(gltf: dict[str, Any], buffers: GltfBuffers) -> tuple[int, int]:
    turn, keep = _collect_accessor_uses(gltf)
    accessors = gltf.get("accessors") or []

    def place(index: int) -> Any:
        acc = accessors[index]
        if acc.get("bufferView") is None:
            return ("accessor", index)
        return (acc["bufferView"], acc.get("byteOffset") or 0)

    kinds: dict[Any, set[str]] = {}
    for index in keep:
        kinds.setdefault(place(index), set()).add("keep")
    for container, key, kind in turn:
        kinds.setdefault(place(container[key]), set()).add(kind)

    done: dict[tuple[int, str], int] = {}
    copied = 0
    for container, key, kind in turn:
        index = container[key]
        if (index, kind) not in done:
            label = f"accessors[{index}]"
            accessor = accessors[index]
            if accessor.get("type") not in _KIND_TYPES[kind]:
                raise BinaryDataError("invalid_accessor", f"{label} has an unexpected type for {key}.")
            flips = _KIND_FLIPS[kind]
            if len(kinds[place(index)]) == 1 and _can_negate_in_place(accessor, buffers, flips, label):
                _negate_in_place(accessor, buffers, flips, label)
                done[(index, kind)] = index
            else:
                done[(index, kind)] = _negated_copy(accessor, buffers, flips, label)
                copied += 1
        container[key] = done[(index, kind)]
    return len(done), copied


def _rotate_node(node: dict[str, Any]) -> None:
    for key, size in (("translation", 3), ("rotation", 4)):
        if _is_number_list(node.get(key), size):
            for c in _FLIPPED_AXES:
                node[key][c] = _neg(node[key][c])
    if _is_number_list(node.get("matrix"), 16):
        for c in _KIND_FLIPS["matrix"]:
            node["matrix"][c] = _neg(node["matrix"][c])

    extensions = node.get("extensions")
    constraint = extensions.get("VRMC_node_constraint") if isinstance(extensions, Mapping) else None
    constraint = constraint.get("constraint") if isinstance(constraint, Mapping) else None
    aim = constraint.get("aim") if isinstance(constraint, Mapping) else None
    if isinstance(aim, dict) and isinstance(aim.get("aimAxis"), str):
        aim["aimAxis"] = _AIM_AXIS_FLIP.get(aim["aimAxis"], aim["aimAxis"])

    extras = node.get("extras")
    twist = extras.get("vrm_convert_twist") if isinstance(extras, Mapping) else None
    if isinstance(twist, Mapping) and _is_number_list(twist.get("roll_axis_vector"), 3):
        for c in _FLIPPED_AXES:
            twist["roll_axis_vector"][c] = _neg(twist["roll_axis_vector"][c])


def _move_cameras_and_lights(nodes: list[dict[str, Any]]) -> int:
    moved = 0
    for node in list(nodes):
        held: dict[str, Any] = {}
        if "camera" in node:
            held["camera"] = node.pop("camera")
        extensions = node.get("extensions")
        if isinstance(extensions, dict) and "KHR_lights_punctual" in extensions:
            held["extensions"] = {"KHR_lights_punctual": extensions.pop("KHR_lights_punctual")}
            if not extensions:
                del node["extensions"]
        if held:
            node.setdefault("children", []).append(len(nodes))
            name = node.get("name")
            nodes.append({"name": f"{name}_view" if name else "view", "rotation": [0, 1, 0, 0], **held})
            moved += 1
    return moved


def rotate_y180(
    gltf: dict[str, Any], bin_chunk: bytes | None = None
) -> tuple[dict[str, Any], bytes | None, dict[str, Any]]:
    """Return ``(gltf, bin_chunk, record)`` with the model turned by 180 degrees.

    The inputs are never modified. When the record status is ``not_rotated``
    they are returned as they came.
    """
    result = copy.deepcopy(gltf)
    try:
        used = set(result.get("extensionsUsed") or []) | set(result.get("extensionsRequired") or [])
        for name in _UNSUPPORTED_EXTENSIONS:
            if name in used:
                raise BinaryDataError(
                    "unsupported_extension", f"The model uses {name}, which this converter cannot read."
                )
        buffers = GltfBuffers(result, bin_chunk)
        accessor_count, copied = _rotate_accessors(result, buffers)
        out_bin = buffers.commit()
    except BinaryDataError as exc:
        return gltf, bin_chunk, {
            "status": STATUS_NOT_ROTATED,
            "reason": exc.reason,
            "detail": exc.detail,
        }

    nodes = result.get("nodes") if isinstance(result.get("nodes"), list) else []
    for node in nodes:
        _rotate_node(node)
    node_count = len(nodes)
    moved = _move_cameras_and_lights(nodes)
    return result, out_bin, {
        "status": STATUS_ROTATED,
        "reason": None,
        "detail": "Turned the whole model by 180 degrees around the Y axis.",
        "nodes": node_count,
        "accessors": accessor_count,
        "accessors_rewritten_as_float": copied,
        "cameras_and_lights_moved": moved,
    }
