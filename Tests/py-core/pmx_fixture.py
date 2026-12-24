"""Writes small synthetic PMX models for the tests. No third-party data."""

import math
import struct
import zlib
from pathlib import Path

TERMS = "利用規約\r\n再配布: 禁止\r\n商用利用: 不可\r\n改変: 可\r\n"
ARM_SLOPE = math.radians(35)

# name, parent, position (PMX units), extra
ARM = (math.cos(ARM_SLOPE), -math.sin(ARM_SLOPE))


def along_arm(x, y, length, z=0.0):
    return (x + ARM[0] * length, y + ARM[1] * length, z)


def skeleton(legs_under="下半身", d_bones=True):
    """Standard and semi-standard bones. Grants are (source, rate)."""
    bones = [
        ("全ての親", None, (0, 0, 0), {}),
        ("センター", "全ての親", (0, 8, 0), {}),
        ("グルーブ", "センター", (0, 8.2, 0), {}),
        ("腰", "グルーブ", (0, 12, 0.3), {}),
        ("上半身", "腰", (0, 12.6, 0), {}),
        ("上半身2", "上半身", (0, 14, 0), {}),
        ("首", "上半身2", (0, 16.4, 0), {}),
        ("頭", "首", (0, 17.2, 0), {}),
        ("両目", "頭", (0, 18, -1), {}),
        ("下半身", "腰", (0, 12.6, 0), {}),
    ]
    for side, s in (("左", 1), ("右", -1)):
        def at(p, s=s):
            return (p[0] * s, p[1], p[2])

        shoulder, arm = (0.3, 15.8, 0), (1.4, 15.6, 0)
        elbow = along_arm(arm[0], arm[1], 3)
        wrist = along_arm(elbow[0], elbow[1], 3)
        bones += [
            (side + "目", "頭", at((0.4, 18, -0.6)), {"grant": ("両目", 1.0)}),
            (side + "肩P", "上半身2", at(shoulder), {}),
            (side + "肩", side + "肩P", at(shoulder), {}),
            (side + "肩C", side + "肩", at(arm), {"grant": (side + "肩P", -1.0)}),
            (side + "腕", side + "肩C", at(arm), {}),
            (side + "腕捩", side + "腕", at(along_arm(arm[0], arm[1], 1.8)), {"axis": at((*ARM, 0))}),
            (side + "腕捩1", side + "腕", at(along_arm(arm[0], arm[1], 0.9)), {"grant": (side + "腕捩", 0.25)}),
            (side + "ひじ", side + "腕捩", at(elbow), {}),
            (side + "手捩", side + "ひじ", at(along_arm(elbow[0], elbow[1], 1.8)), {"axis": at((*ARM, 0))}),
            (side + "手捩1", side + "ひじ", at(along_arm(elbow[0], elbow[1], 0.9)), {"grant": (side + "手捩", 0.25)}),
            (side + "手首", side + "手捩", at(wrist), {}),
            (side + "親指１", side + "手首", at(along_arm(wrist[0], wrist[1], 0.3, -0.3)), {}),
            (side + "中指１", side + "手首", at(along_arm(wrist[0], wrist[1], 0.9)), {}),
            (side + "袖補助", side + "腕捩", at(along_arm(elbow[0], elbow[1], 0.0, 0.3)), {"grant": (side + "ひじ", 0.5)}),
            (side + "足", legs_under, at((0.9, 11, 0)), {}),
            (side + "ひざ", side + "足", at((0.9, 6, -0.1)), {}),
            (side + "足首", side + "ひざ", at((0.9, 1.4, 0.2)), {}),
            (side + "つま先", side + "足首", at((0.9, 0, -1.4)), {}),
        ]
        if d_bones:
            bones += [
                (side + "足D", legs_under, at((0.9, 11, 0)), {"grant": (side + "足", 1.0)}),
                (side + "ひざD", side + "足D", at((0.9, 6, -0.1)), {"grant": (side + "ひざ", 1.0)}),
                (side + "足首D", side + "ひざD", at((0.9, 1.4, 0.2)), {"grant": (side + "足首", 1.0)}),
                (side + "足先EX", side + "足首D", at((0.9, 0.5, -0.8)), {}),
            ]
        bones.append(
            (side + "足ＩＫ", "全ての親", at((0.9, 1.4, 0.2)),
             {"ik": (side + "足首", [side + "ひざ", side + "足"])})
        )
    return bones


class PmxModel:
    """Editable model; ``build`` returns the PMX bytes."""

    def __init__(self, bones, encoding=0, comment="synthetic test model", index_size=2):
        self.bones = bones
        self.encoding = encoding
        self.comment = comment
        self.index_size = index_size
        self.name = "試験モデル"
        self.vertices = []  # (position, normal, uv, kind, bones, weights, extra)
        self.materials = []  # dicts with faces
        self.textures = []
        self.morphs = []  # (name, kind, offsets)
        self.edge_scales = {}  # vertex -> edge width scale, when not 1
        self.rigid_bodies = []  # see body()
        self.joints = []  # see joint()

    def body(self, name, bone, position, shape=2, size=(0.1, 0.5, 0), mode=0, group=0, mask=0xFFFF,
             rotation=(0, 0, 0), mass=1.0, damping=0.5):
        """Rigid body. Shapes: 0 sphere, 1 box, 2 capsule. Returns its index."""
        index = -1 if bone is None else self.bone(bone)
        self.rigid_bodies.append(
            (name, index, group, mask, shape, (*size, *position, *rotation, mass, damping, damping, 0, 0.5), mode))
        return len(self.rigid_bodies) - 1

    def joint(self, a, b, position, degrees=((-10, 10),) * 3, spring=(0, 0, 0), slide=0.0):
        """Joint between two bodies with angle limits (low, high) per axis."""
        low, high = zip(*[[math.radians(v) for v in pair] for pair in degrees])
        self.joints.append(
            (a, b, (*position, 0, 0, 0, *[-slide] * 3, *[slide] * 3, *low, *high, 0, 0, 0, *spring)))

    def bone(self, name):
        return [b[0] for b in self.bones].index(name)

    def position(self, name):
        return self.bones[self.bone(name)][2]

    def box(self, start, end, half, skin):
        """Closed box from start to end. ``skin(t)`` gives (kind, bones, weights) at t in 0..1.

        Returns the faces (clockwise from outside in left-handed space).
        """
        axis = [b - a for a, b in zip(start, end)]
        length = math.sqrt(sum(c * c for c in axis))
        axis = [c / length for c in axis]
        helper = (0, 0, 1) if abs(axis[2]) < 0.9 else (0, 1, 0)

        def cross(a, b):
            return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])

        u = cross(helper, axis)
        size = math.sqrt(sum(c * c for c in u))
        u = [c / size for c in u]
        v = cross(axis, u)
        first = len(self.vertices)
        for ring in range(3):
            t = ring / 2
            kind, names, weights = skin(t)
            for a, b in ((1, 1), (-1, 1), (-1, -1), (1, -1)):
                offset = [(a * p + b * q) * half for p, q in zip(u, v)]
                normal = [c / (half * math.sqrt(2)) for c in offset]
                point = [s + n * length * t + o for s, n, o in zip(start, axis, offset)]
                uv = ((a + 1) / 2, t)
                self.vertices.append((point, normal, uv, kind, [self.bone(n) for n in names], weights))
        faces = []
        for ring in range(2):
            for k in range(4):
                a, b = first + ring * 4 + k, first + ring * 4 + (k + 1) % 4
                faces += [a, b, a + 4, b, b + 4, a + 4]
        top = first + 8
        faces += [first, first + 2, first + 1, first, first + 3, first + 2]
        faces += [top, top + 1, top + 2, top, top + 2, top + 3]
        return faces

    def ball(self, centre, radius, bone, steps=16):
        """Smooth sphere bound to one bone. Returns its faces."""
        first = len(self.vertices)
        for i in range(steps + 1):
            for j in range(2 * steps + 1):
                a, b = math.pi * i / steps, math.pi * j / steps
                n = (math.sin(a) * math.sin(b), math.cos(a), -math.sin(a) * math.cos(b))
                point = [c + radius * k for c, k in zip(centre, n)]
                self.vertices.append((point, n, (j / steps / 2, i / steps), 0, [self.bone(bone)], [1.0]))
        faces = []
        for i in range(steps):
            for j in range(2 * steps):
                a = first + i * (2 * steps + 1) + j
                b = a + 2 * steps + 1
                faces += [a, a + 1, b, a + 1, b + 1, b]
        return faces

    def text(self, value):
        raw = value.encode("utf-16-le" if self.encoding == 0 else "utf-8")
        return struct.pack("<i", len(raw)) + raw

    def build(self, version=2.0):
        n = self.index_size
        signed = {1: "b", 2: "h", 4: "i"}[n]
        unsigned = {1: "B", 2: "H", 4: "i"}[n]
        out = [b"PMX ", struct.pack("<fB", version, 8), bytes([self.encoding, 0] + [n] * 6)]
        out += [self.text(t) for t in (self.name, "test model", self.comment, "")]

        out.append(struct.pack("<i", len(self.vertices)))
        for number, (point, normal, uv, kind, bones, weights) in enumerate(self.vertices):
            out.append(struct.pack("<8fB", *point, *normal, *uv, kind))
            count = {0: 1, 1: 2, 2: 4, 3: 2, 4: 4}[kind]
            bones = (list(bones) + [-1] * 4)[:count]
            out.append(struct.pack(f"<{count}{signed}", *bones))
            if kind in (1, 3):
                out.append(struct.pack("<f", weights[0]))
            if kind == 3:
                out.append(struct.pack("<9f", *point, *point, *point))
            if kind in (2, 4):
                out.append(struct.pack("<4f", *(list(weights) + [0.0] * 4)[:4]))
            out.append(struct.pack("<f", self.edge_scales.get(number, 1.0)))

        faces = [i for m in self.materials for i in m["faces"]]
        out.append(struct.pack(f"<i{len(faces)}{unsigned}", len(faces), *faces))
        out.append(struct.pack("<i", len(self.textures)))
        out += [self.text(t) for t in self.textures]

        out.append(struct.pack("<i", len(self.materials)))
        for m in self.materials:
            out += [self.text(m["name"]), self.text("")]
            out.append(struct.pack("<4f3ff3f", *m.get("diffuse", (0.6, 0.5, 0.4, 1)), *m.get("specular", (0, 0, 0)), 5, *m.get("ambient", (0.4, 0.3, 0.2))))
            out.append(struct.pack("<B4ff", m.get("flags", 0x10), *m.get("edge", (0, 0, 0, 1)), m.get("edge_size", 1)))
            shared, toon = m.get("toon", (True, 2))
            out.append(struct.pack(f"<2{signed}BB", m.get("texture", -1), m.get("sphere", -1), m.get("sphere_mode", 0), shared))
            out.append(struct.pack("<B" if shared else f"<{signed}", toon))
            out += [self.text("memo"), struct.pack("<i", len(m["faces"]))]

        out.append(struct.pack("<i", len(self.bones)))
        for name, parent, position, extra in self.bones:
            flags = 0x001E | (0x0100 if "grant" in extra else 0)
            flags |= (0x0400 if "axis" in extra else 0) | (0x20 if "ik" in extra else 0)
            out += [self.text(name), self.text("")]
            out.append(struct.pack(f"<3f{signed}iH3f", *position, -1 if parent is None else self.bone(parent), 0, flags, 0, 0, 0))
            if "grant" in extra:
                out.append(struct.pack(f"<{signed}f", self.bone(extra["grant"][0]), extra["grant"][1]))
            if "axis" in extra:
                out.append(struct.pack("<3f", *extra["axis"]))
            if "ik" in extra:
                target, links = extra["ik"]
                out.append(struct.pack(f"<{signed}ifi", self.bone(target), 40, 2.0, len(links)))
                for link in links:
                    out.append(struct.pack(f"<{signed}B", self.bone(link), 0))

        out.append(struct.pack("<i", len(self.morphs)))
        for name, kind, offsets in self.morphs:
            out += [self.text(name), self.text(""), struct.pack("<BBi", 1, kind, len(offsets))]
            layout = {0: f"<{signed}f", 1: f"<{unsigned}3f", 8: f"<{signed}B28f"}[kind]
            out += [struct.pack(layout, *entry) for entry in offsets]

        out.append(struct.pack("<i", 1))
        out += [self.text("Root"), self.text("Root"), struct.pack(f"<BiB{signed}", 1, 1, 0, 0)]
        out.append(struct.pack("<i", len(self.rigid_bodies)))
        for name, bone, group, mask, shape, values, mode in self.rigid_bodies:
            out += [self.text(name), self.text("")]
            out.append(struct.pack(f"<{signed}BHB14fB", bone, group, mask, shape, *values, mode))
        out.append(struct.pack("<i", len(self.joints)))
        for a, b, values in self.joints:
            out += [self.text("joint"), self.text(""), struct.pack(f"<B2{signed}24f", 0, a, b, *values)]
        return b"".join(out)


def humanoid(legs_under="下半身", d_bones=True, **options):
    """A box figure in an A pose with every feature the converter handles."""
    model = PmxModel(skeleton(legs_under, d_bones), **options)
    at = model.position

    def solid(name):
        return lambda t: (0, [name], [1.0])

    def blend(a, b, kind=1):
        return lambda t: (kind, [a, b], [1 - t, t])

    body = []
    body += model.box((0, 11.5, 0), at("上半身"), 0.9, solid("下半身"))
    body += model.box(at("上半身"), at("首"), 0.8, blend("上半身", "上半身2"))
    leg = "D" if d_bones else ""
    limbs = []
    model.parts = {}
    for side in "左右":
        for key, faces in (
            ("upper", model.box(at(side + "腕"), at(side + "ひじ"), 0.3, solid(side + "腕"))),
            ("lower", model.box(at(side + "ひじ"), at(side + "手首"), 0.25, solid(side + "ひじ"))),
            ("hand", model.box(at(side + "手首"), at(side + "中指１"), 0.2, solid(side + "手首"))),
            ("twist", model.box(at(side + "手捩1"), at(side + "手捩"), 0.35, blend(side + "手捩1", side + "手捩"))),
            ("sleeve", model.box(at(side + "袖補助"), at(side + "手捩1"), 0.4, solid(side + "袖補助"))),
            ("thigh", model.box(at(side + "足"), at(side + "ひざ"), 0.45, blend(side + "足" + leg, side + "ひざ" + leg, 3))),
            ("shin", model.box(at(side + "ひざ"), at(side + "足首"), 0.4, blend(side + "ひざ" + leg, side + "足首" + leg, 4))),
            ("foot", model.box(at(side + "足首"), at(side + "つま先"), 0.35, blend(side + "足首" + leg, side + ("足先EX" if d_bones else "足首")))),
        ):
            model.parts[side + key] = faces
            limbs += faces
    face_start = len(model.vertices)
    face = model.box(at("頭"), (0, 19, 0), 0.7, solid("頭"))
    # Bound to a bone above the hips: must follow the hips in the VRM.
    belt = model.box((0, 11.9, 0), (0, 12.1, 0), 1.0, solid("センター"))
    model.parts.update(body=body, face=face, belt=belt)

    model.textures = ["tex\\Body.BMP", "tex/face.png", "..\\..\\secret.png", "tex/none.dds"]
    model.materials = [
        {"name": "体", "faces": body + belt, "texture": 0, "flags": 0x11},
        {"name": "手足", "faces": limbs, "texture": 2},
        {"name": "顔", "faces": face, "texture": 1},
    ]
    hand = model.parts["左hand"][0]
    model.morphs = [
        ("あ", 1, [(face_start + 8, 0.0, 0.5, -0.25)]),
        ("まばたき", 1, [(face_start + 9, 0.0, -0.5, 0.0)]),
        ("手の形", 1, [(hand, *along_arm(0, 0, 1.0))]),
        ("まとめ", 0, [(0, 0.5), (1, 1.0)]),
        ("赤くなる", 8, [(2, 0, *([1.0] * 28))]),
        *((name, 1, [(face_start + 10, 0.1 * i, 0.0, 0.0)]) for i, name in enumerate("いうえお", 1)),
    ]
    held = model.body("body0", "頭", at("頭"), shape=0, size=(1, 0, 0))
    loose = model.body("body1", "両目", (0, 18, -1), mode=1)  # moves nothing: no weights
    model.joint(held, loose, (0, 18, -1))
    return model


def png(width, height, rows, color=6, extra=b"", filters=None):
    """Encode raw rows as PNG, optionally with real row filters (for decoder tests)."""
    def chunk(tag, body):
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body))

    bpp = {2: 3, 3: 1, 4: 2, 6: 4}[color]
    raw = bytearray()
    prev = bytes(len(rows[0]))
    for y, row in enumerate(rows):
        kind = filters[y % len(filters)] if filters else 0
        raw.append(kind)
        for i, value in enumerate(row):
            a = row[i - bpp] if i >= bpp else 0
            b = prev[i]
            c = prev[i - bpp] if i >= bpp else 0
            p = a + b - c
            paeth = min((abs(p - a), 0, a), (abs(p - b), 1, b), (abs(p - c), 2, c))[2]
            raw.append((value - (0, a, b, (a + b) // 2, paeth)[kind]) & 255)
        prev = row
    head = struct.pack(">IIBBBBB", width, height, 8, color, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", head) + extra
        + chunk(b"IDAT", zlib.compress(bytes(raw))) + chunk(b"IEND", b"")
    )


def bmp24(width, height, pixels):
    """Bottom-up 24-bit BMP from top-down rows of (r, g, b)."""
    body = b""
    for row in reversed(pixels):
        line = b"".join(bytes((b, g, r)) for r, g, b in row)
        body += line + b"\0" * (-len(line) % 4)
    return (
        b"BM" + struct.pack("<IHHI", 54 + len(body), 0, 0, 54)
        + struct.pack("<IiiHHIIiiII", 40, width, height, 1, 24, 0, len(body), 0, 0, 0, 0) + body
    )


def save(model, folder, terms=TERMS, version=2.0):
    """Write the model, its textures and (unless None) its terms. Returns the PMX path."""
    folder = Path(folder)
    (folder / "TEX").mkdir(parents=True, exist_ok=True)
    colours = [[(200, 40, 40), (40, 200, 40)], [(40, 40, 200), (220, 220, 40)]]
    (folder / "TEX" / "body.bmp").write_bytes(bmp24(2, 2, colours))
    rows = [bytes([250, 210, 180, 255] * 4)] * 4
    (folder / "TEX" / "face.png").write_bytes(png(4, 4, rows))
    if terms is not None:
        (folder / "readme.txt").write_bytes(terms.encode("cp932"))
    path = folder / "model.pmx"
    path.write_bytes(model.build(version))
    return path
