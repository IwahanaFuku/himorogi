"""PMX 2.0 / 2.1 binary reader (standard library only, strictly read-only).

Reads every section up to the joints into plain Python data. Coordinates are
returned exactly as stored in the file: left-handed, Y up, the model facing -Z,
clockwise front faces. Soft bodies (2.1) are counted but not parsed.

The header is parsed by ``pmx_terms_gate.parse_pmx_header`` so the terms check
and the conversion can never disagree about the same file.

Layout reference: "PMX (Polygon Model eXtended) 2.0, 2.1 File Format
Specifications" (https://gist.github.com/felixjones/f8a06bd48f9da9a4539f).
"""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass, field

from pmx_terms_gate import PmxMetadata, PmxParseError, _read_pmx_text_buf, parse_pmx_header

BDEF1, BDEF2, BDEF4, SDEF, QDEF = range(5)
DEFORM_NAMES = ("BDEF1", "BDEF2", "BDEF4", "SDEF", "QDEF")

BONE_TAIL_IS_BONE = 0x0001
BONE_IK = 0x0020
BONE_GRANT_LOCAL = 0x0080
BONE_GRANT_ROTATION = 0x0100
BONE_GRANT_TRANSLATION = 0x0200
BONE_FIXED_AXIS = 0x0400
BONE_LOCAL_AXES = 0x0800
BONE_EXTERNAL_PARENT = 0x2000

MATERIAL_DOUBLE_SIDED = 0x01
MATERIAL_EDGE = 0x10
MATERIAL_VERTEX_COLOR = 0x20
MATERIAL_POINTS = 0x40
MATERIAL_LINES = 0x80

(
    MORPH_GROUP,
    MORPH_VERTEX,
    MORPH_BONE,
    MORPH_UV,
    MORPH_UV1,
    MORPH_UV2,
    MORPH_UV3,
    MORPH_UV4,
    MORPH_MATERIAL,
    MORPH_FLIP,
    MORPH_IMPULSE,
) = range(11)
MORPH_NAMES = (
    "group", "vertex", "bone", "uv", "uv1", "uv2", "uv3", "uv4", "material", "flip", "impulse",
)


@dataclass
class PmxMaterial:
    name: str
    name_en: str
    diffuse: tuple[float, ...]
    specular: tuple[float, ...]
    specular_power: float
    ambient: tuple[float, ...]
    flags: int
    edge_color: tuple[float, ...]
    edge_size: float
    texture: int
    sphere_texture: int
    sphere_mode: int
    shared_toon: bool
    toon: int
    memo: str
    index_count: int


@dataclass
class PmxIkLink:
    bone: int
    limits: tuple[float, ...] | None


@dataclass
class PmxIk:
    target: int
    loops: int
    limit_angle: float
    links: list[PmxIkLink]


@dataclass
class PmxBone:
    name: str
    name_en: str
    position: tuple[float, float, float]
    parent: int
    layer: int
    flags: int
    tail_bone: int | None = None
    tail_offset: tuple[float, ...] | None = None
    grant_parent: int | None = None
    grant_rate: float = 0.0
    fixed_axis: tuple[float, ...] | None = None
    local_axes: tuple[float, ...] | None = None
    external_parent: int | None = None
    ik: PmxIk | None = None


@dataclass
class PmxMorph:
    name: str
    name_en: str
    panel: int
    kind: int
    # One tuple per offset, in file order: (index, values...).
    offsets: list[tuple]


@dataclass
class PmxDisplayFrame:
    name: str
    name_en: str
    special: bool
    # ("bone" | "morph", index)
    entries: list[tuple[str, int]]


@dataclass
class PmxRigidBody:
    name: str
    name_en: str
    bone: int
    group: int
    no_collision_mask: int
    shape: int
    size: tuple[float, ...]
    position: tuple[float, ...]
    rotation: tuple[float, ...]
    mass: float
    linear_damping: float
    angular_damping: float
    restitution: float
    friction: float
    mode: int


@dataclass
class PmxJoint:
    name: str
    name_en: str
    kind: int
    body_a: int
    body_b: int
    # position, rotation, position min/max, rotation min/max, position/rotation spring
    values: tuple[float, ...]


@dataclass
class PmxModel:
    metadata: PmxMetadata
    additional_uv_count: int
    positions: list[tuple[float, float, float]] = field(default_factory=list)
    normals: list[tuple[float, float, float]] = field(default_factory=list)
    uvs: list[tuple[float, float]] = field(default_factory=list)
    additional_uvs: list[tuple[float, ...]] = field(default_factory=list)
    deform_kinds: bytearray = field(default_factory=bytearray)
    # Raw (bones, weights) per vertex, exactly as stored.
    deforms: list[tuple[tuple[int, ...], tuple[float, ...]]] = field(default_factory=list)
    # vertex -> (C, R0, R1) as nine floats
    sdef: dict[int, tuple[float, ...]] = field(default_factory=dict)
    edge_scales: list[float] = field(default_factory=list)
    indices: tuple[int, ...] = ()
    textures: list[str] = field(default_factory=list)
    materials: list[PmxMaterial] = field(default_factory=list)
    bones: list[PmxBone] = field(default_factory=list)
    morphs: list[PmxMorph] = field(default_factory=list)
    display_frames: list[PmxDisplayFrame] = field(default_factory=list)
    rigid_bodies: list[PmxRigidBody] = field(default_factory=list)
    joints: list[PmxJoint] = field(default_factory=list)
    soft_body_count: int = 0
    trailing_bytes: int = 0


_SIGNED = {1: "b", 2: "h", 4: "i"}
_VERTEX = {1: "B", 2: "H", 4: "i"}


class _Cursor:
    """Bounds-checked reader; every failure names the section it happened in."""

    def __init__(self, data: bytes, offset: int, encoding: str) -> None:
        self.data = data
        self.pos = offset
        self.encoding = encoding
        self.where = "header"

    def fail(self, message: str) -> PmxParseError:
        return PmxParseError(f"PMX {self.where}: {message}")

    def read(self, fmt: struct.Struct) -> tuple:
        if self.pos + fmt.size > len(self.data):
            raise self.fail(f"file ends early at byte {self.pos} (needs {fmt.size} more bytes)")
        values = fmt.unpack_from(self.data, self.pos)
        self.pos += fmt.size
        return values

    def text(self, name: str) -> str:
        value, self.pos = _read_pmx_text_buf(
            self.data, self.pos, self.encoding, f"{self.where} {name}"
        )
        return value

    def count(self, what: str, min_size: int) -> int:
        """Read a count, rejecting one that cannot fit in the rest of the file."""
        (value,) = self.read(_INT)
        left = len(self.data) - self.pos
        if value < 0 or value * min_size > left:
            raise self.fail(f"impossible {what} count {value} ({left} bytes left in the file)")
        return value


_INT = struct.Struct("<i")
_BYTE = struct.Struct("<B")


def _finite(cur: _Cursor, values: tuple, what: str) -> tuple:
    for value in values:
        if not math.isfinite(value):
            raise cur.fail(f"{what} contains a value that is not a finite number")
    return values


def _check_index(cur: _Cursor, index: int, count: int, what: str) -> None:
    if index < -1 or index >= count:
        raise cur.fail(f"{what} index {index} is out of range (count {count})")


def read_pmx(data: bytes) -> PmxModel:
    """Parse a whole PMX file; raises ``PmxParseError`` on malformed input."""
    metadata, globals_, offset = parse_pmx_header(data)
    uv_count = globals_[1]
    if uv_count > 4:
        raise PmxParseError(f"PMX header: invalid additional UV count {uv_count} (0 to 4)")
    names = ("vertex", "texture", "material", "bone", "morph", "rigid body")
    for name, size in zip(names, globals_[2:8]):
        if size not in _SIGNED:
            raise PmxParseError(f"PMX header: invalid {name} index size {size} (1, 2 or 4)")
    vertex_t = _VERTEX[globals_[2]]
    texture_t, material_t, bone_t, morph_t, rigid_t = (_SIGNED[n] for n in globals_[3:8])

    model = PmxModel(metadata=metadata, additional_uv_count=uv_count)
    cur = _Cursor(data, offset, metadata.encoding or "utf-8")
    _read_vertices(cur, model, bone_t)
    _read_faces(cur, model, vertex_t)
    cur.where = "textures"
    model.textures = [cur.text(f"#{i}") for i in range(cur.count("texture", 4))]
    _read_materials(cur, model, texture_t)
    _read_bones(cur, model, bone_t)
    _read_morphs(cur, model, (vertex_t, material_t, bone_t, morph_t, rigid_t))
    _read_frames(cur, model, bone_t, morph_t)
    _read_physics(cur, model, bone_t, rigid_t)
    if metadata.version == 2.1 and cur.pos < len(data):
        cur.where = "soft bodies"
        model.soft_body_count = cur.count("soft body", 1)
    model.trailing_bytes = len(data) - cur.pos
    _check_references(cur, model)
    return model


def _read_vertices(cur: _Cursor, model: PmxModel, bone_t: str) -> None:
    cur.where = "vertices"
    uv_floats = 4 * model.additional_uv_count
    prefix = struct.Struct(f"<{8 + uv_floats}fB")
    # Bones, weights, (SDEF: C R0 R1), then the edge scale.
    shapes = {
        BDEF1: (1, struct.Struct(f"<{bone_t}f")),
        BDEF2: (2, struct.Struct(f"<2{bone_t}2f")),
        BDEF4: (4, struct.Struct(f"<4{bone_t}5f")),
        SDEF: (2, struct.Struct(f"<2{bone_t}11f")),
        QDEF: (4, struct.Struct(f"<4{bone_t}5f")),
    }
    count = cur.count("vertex", prefix.size + shapes[BDEF1][1].size)
    data, pos, end = cur.data, cur.pos, len(cur.data)
    positions, normals, uvs = model.positions, model.normals, model.uvs
    kinds, deforms, edges = model.deform_kinds, model.deforms, model.edge_scales
    isfinite = math.isfinite
    for i in range(count):
        if pos + prefix.size > end:
            raise cur.fail(f"file ends early in vertex {i}")
        head = prefix.unpack_from(data, pos)
        pos += prefix.size
        kind = head[-1]
        shape = shapes.get(kind)
        if shape is None:
            raise cur.fail(f"vertex {i} has unknown weight type {kind}")
        bones_n, fmt = shape
        if pos + fmt.size > end:
            raise cur.fail(f"file ends early in vertex {i}")
        rest = fmt.unpack_from(data, pos)
        pos += fmt.size
        # A sum is finite only when every term is.
        if not isfinite(sum(head[:8])) or not isfinite(sum(rest[bones_n:])):
            raise cur.fail(f"vertex {i} contains a value that is not a finite number")
        positions.append(head[0:3])
        normals.append(head[3:6])
        uvs.append(head[6:8])
        if uv_floats:
            model.additional_uvs.append(head[8:-1])
        kinds.append(kind)
        if kind == BDEF1:
            weights = (1.0,)
        elif kind in (BDEF2, SDEF):
            weights = (rest[2], 1.0 - rest[2])
            if kind == SDEF:
                model.sdef[i] = rest[3:12]
        else:
            weights = rest[4:8]
        deforms.append((rest[:bones_n], weights))
        edges.append(rest[-1])
    cur.pos = pos


def _read_faces(cur: _Cursor, model: PmxModel, vertex_t: str) -> None:
    cur.where = "faces"
    count = cur.count("face index", struct.calcsize(vertex_t))
    if count % 3:
        raise cur.fail(f"face index count {count} is not a multiple of 3")
    model.indices = cur.read(struct.Struct(f"<{count}{vertex_t}"))
    if count and not (0 <= min(model.indices) and max(model.indices) < len(model.positions)):
        raise cur.fail(f"a face uses a vertex that does not exist (count {len(model.positions)})")


def _read_materials(cur: _Cursor, model: PmxModel, texture_t: str) -> None:
    cur.where = "materials"
    head = struct.Struct(f"<11fB5f2{texture_t}2B")
    toon_ref = struct.Struct(f"<{texture_t}")
    total = 0
    for i in range(cur.count("material", head.size)):
        cur.where = f"material {i}"
        name, name_en = cur.text("name"), cur.text("english name")
        v = cur.read(head)
        _finite(cur, v[:17], "material")
        shared = v[20] == 1
        (toon,) = cur.read(_BYTE if shared else toon_ref)
        for what, index in (("texture", v[17]), ("sphere texture", v[18])):
            _check_index(cur, index, len(model.textures), what)
        if not shared:
            _check_index(cur, toon, len(model.textures), "toon texture")
        memo = cur.text("memo")
        (index_count,) = cur.read(_INT)
        if index_count < 0 or index_count % 3:
            raise cur.fail(f"invalid face index count {index_count}")
        total += index_count
        model.materials.append(
            PmxMaterial(
                name, name_en, v[0:4], v[4:7], v[7], v[8:11], v[11], v[12:16], v[16],
                v[17], v[18], v[19], shared, toon, memo, index_count,
            )
        )
    cur.where = "materials"
    if total != len(model.indices):
        raise cur.fail(f"materials cover {total} face indices, the file has {len(model.indices)}")


def _read_bones(cur: _Cursor, model: PmxModel, bone_t: str) -> None:
    cur.where = "bones"
    index = struct.Struct(f"<{bone_t}")
    head = struct.Struct(f"<3f{bone_t}iH")
    vec3 = struct.Struct("<3f")
    grant = struct.Struct(f"<{bone_t}f")
    axes = struct.Struct("<6f")
    ik_head = struct.Struct(f"<{bone_t}ifi")
    link_head = struct.Struct(f"<{bone_t}B")
    for i in range(cur.count("bone", 8 + head.size)):
        cur.where = f"bone {i}"
        name, name_en = cur.text("name"), cur.text("english name")
        x, y, z, parent, layer, flags = cur.read(head)
        _finite(cur, (x, y, z), "position")
        bone = PmxBone(name, name_en, (x, y, z), parent, layer, flags)
        if flags & BONE_TAIL_IS_BONE:
            (bone.tail_bone,) = cur.read(index)
        else:
            bone.tail_offset = cur.read(vec3)
        if flags & (BONE_GRANT_ROTATION | BONE_GRANT_TRANSLATION):
            bone.grant_parent, bone.grant_rate = cur.read(grant)
            _finite(cur, (bone.grant_rate,), "grant rate")
        if flags & BONE_FIXED_AXIS:
            bone.fixed_axis = cur.read(vec3)
        if flags & BONE_LOCAL_AXES:
            bone.local_axes = cur.read(axes)
        if flags & BONE_EXTERNAL_PARENT:
            (bone.external_parent,) = cur.read(_INT)
        if flags & BONE_IK:
            target, loops, angle, link_count = cur.read(ik_head)
            if link_count < 0 or link_count * link_head.size > len(cur.data) - cur.pos:
                raise cur.fail(f"impossible IK link count {link_count}")
            links = []
            for _ in range(link_count):
                link, limited = cur.read(link_head)
                links.append(PmxIkLink(link, cur.read(axes) if limited == 1 else None))
            bone.ik = PmxIk(target, loops, angle, links)
        model.bones.append(bone)


def _read_morphs(cur: _Cursor, model: PmxModel, types: tuple[str, ...]) -> None:
    vertex_t, material_t, bone_t, morph_t, rigid_t = types
    uv = struct.Struct(f"<{vertex_t}4f")
    layouts = {
        MORPH_GROUP: struct.Struct(f"<{morph_t}f"),
        MORPH_VERTEX: struct.Struct(f"<{vertex_t}3f"),
        MORPH_BONE: struct.Struct(f"<{bone_t}7f"),
        **{kind: uv for kind in range(MORPH_UV, MORPH_UV4 + 1)},
        MORPH_MATERIAL: struct.Struct(f"<{material_t}B28f"),
        MORPH_FLIP: struct.Struct(f"<{morph_t}f"),
        MORPH_IMPULSE: struct.Struct(f"<{rigid_t}B6f"),
    }
    cur.where = "morphs"
    for i in range(cur.count("morph", 14)):
        cur.where = f"morph {i}"
        name, name_en = cur.text("name"), cur.text("english name")
        (panel,), (kind,) = cur.read(_BYTE), cur.read(_BYTE)
        layout = layouts.get(kind)
        if layout is None:
            raise cur.fail(f"unknown morph type {kind}")
        count = cur.count("offset", layout.size)
        end = cur.pos + count * layout.size
        offsets = list(layout.iter_unpack(cur.data[cur.pos : end]))
        cur.pos = end
        for entry in offsets:
            if not math.isfinite(sum(entry)):
                raise cur.fail("an offset contains a value that is not a finite number")
        model.morphs.append(PmxMorph(name, name_en, panel, kind, offsets))


def _read_frames(cur: _Cursor, model: PmxModel, bone_t: str, morph_t: str) -> None:
    readers = {0: ("bone", struct.Struct(f"<{bone_t}")), 1: ("morph", struct.Struct(f"<{morph_t}"))}
    cur.where = "display frames"
    for i in range(cur.count("display frame", 13)):
        cur.where = f"display frame {i}"
        name, name_en = cur.text("name"), cur.text("english name")
        (special,) = cur.read(_BYTE)
        entries = []
        for _ in range(cur.count("entry", 2)):
            (kind,) = cur.read(_BYTE)
            if kind not in readers:
                raise cur.fail(f"unknown entry type {kind}")
            label, fmt = readers[kind]
            entries.append((label, cur.read(fmt)[0]))
        model.display_frames.append(PmxDisplayFrame(name, name_en, special == 1, entries))


def _read_physics(cur: _Cursor, model: PmxModel, bone_t: str, rigid_t: str) -> None:
    body = struct.Struct(f"<{bone_t}BHB14fB")
    joint = struct.Struct(f"<B2{rigid_t}24f")
    cur.where = "rigid bodies"
    for i in range(cur.count("rigid body", 8 + body.size)):
        cur.where = f"rigid body {i}"
        name, name_en = cur.text("name"), cur.text("english name")
        v = cur.read(body)
        _finite(cur, v[4:18], "rigid body")
        model.rigid_bodies.append(
            PmxRigidBody(name, name_en, *v[0:4], v[4:7], v[7:10], v[10:13], *v[13:19])
        )
    cur.where = "joints"
    for i in range(cur.count("joint", 8 + joint.size)):
        cur.where = f"joint {i}"
        name, name_en = cur.text("name"), cur.text("english name")
        v = cur.read(joint)
        _finite(cur, v[3:], "joint")
        model.joints.append(PmxJoint(name, name_en, v[0], v[1], v[2], v[3:]))


def _check_references(cur: _Cursor, model: PmxModel) -> None:
    """Check references to sections that come later in the file."""
    bones = len(model.bones)
    cur.where = "vertices"
    for i, (indices, _) in enumerate(model.deforms):
        for index in indices:
            if index < -1 or index >= bones:
                raise cur.fail(f"vertex {i} uses bone {index} which does not exist (count {bones})")

    for i, bone in enumerate(model.bones):
        cur.where = f"bone {i} ({bone.name})"
        _check_index(cur, bone.parent, bones, "parent bone")
        if bone.grant_parent is not None:
            _check_index(cur, bone.grant_parent, bones, "grant bone")
        if bone.ik is not None:
            _check_index(cur, bone.ik.target, bones, "IK target")
            for link in bone.ik.links:
                _check_index(cur, link.bone, bones, "IK link")
    state = bytearray(bones)  # 1: on the current path, 2: known to reach a root
    for start in range(bones):
        path = []
        index = start
        while index >= 0 and not state[index]:
            state[index] = 1
            path.append(index)
            index = model.bones[index].parent
        if index >= 0 and state[index] == 1:
            cur.where = f"bone {index} ({model.bones[index].name})"
            raise cur.fail("the bone is its own ancestor (parent loop)")
        for index in path:
            state[index] = 2

    limits = {
        MORPH_GROUP: len(model.morphs),
        MORPH_FLIP: len(model.morphs),
        MORPH_BONE: bones,
        MORPH_MATERIAL: len(model.materials),
        MORPH_IMPULSE: len(model.rigid_bodies),
    }
    for i, morph in enumerate(model.morphs):
        cur.where = f"morph {i} ({morph.name})"
        limit = limits.get(morph.kind, len(model.positions))
        for entry in morph.offsets:
            _check_index(cur, entry[0], limit, "target")
    for i, rigid in enumerate(model.rigid_bodies):
        cur.where = f"rigid body {i} ({rigid.name})"
        _check_index(cur, rigid.bone, bones, "bone")
