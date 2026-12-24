"""PMX materials and textures to glTF materials with VRMC_materials_mtoon 1.0.

What MMD draws, and what it becomes
-----------------------------------
- Lit colour = min(1, ambient + diffuse * light) * texture * toon, with MMD's
  default light of 154/255. The sum becomes the base colour factor.
- Toon: a vertical ramp looked up by the angle between normal and light. MToon
  has one lit colour, one shade colour and one soft border, so the ramp is
  fitted with those (``fit_toon``) and the remaining error is reported. The ten
  shared toons are parts of MMD itself; only fitted numbers are stored in
  ``rules/pmx_materials.json``, not the images.
- Added sphere texture = matcap. Multiplied spheres and sub-textures have no
  MToon counterpart and are listed as not ported.
- Edge: the width in MMD does not depend on the distance, so it becomes a
  screen-space outline. Per-vertex scales are drawn into a width texture.
- MMD draws materials in file order and always writes depth. Blended materials
  keep that with ``transparentWithZWrite`` and ``renderQueueOffsetNumber``.

References (read, not copied): the VRMC_materials_mtoon 1.0 specification,
https://github.com/vrm-c/vrm-specification/tree/master/specification/VRMC_materials_mtoon-1.0
"""

from __future__ import annotations

import json
import math
import re
import unicodedata
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import image_png
import pmx_reader as px

RULES_PATH = Path(__file__).resolve().parent / "rules" / "pmx_materials.json"
# MMD's default light colour is 154/255.
MMD_LIGHT = 154 / 255
MASK_SIZE = 256  # side of a generated outline width texture


def norm_name(name: str) -> str:
    return unicodedata.normalize("NFKC", name).strip().casefold()


def _name_keys(name: str) -> set[str]:
    """Spellings a file name may have after unpacking a Shift_JIS archive."""
    keys = {norm_name(name)}
    for wrong in ("cp437", "cp850", "cp1252", "latin-1"):
        try:
            keys.add(norm_name(name.encode(wrong).decode("cp932")))
        except UnicodeError:
            pass
    try:
        keys.add(norm_name(name.encode("utf-8", "surrogateescape").decode("cp932")))
    except UnicodeError:
        pass
    return keys


def find_texture(folder: Path, reference: str) -> tuple[Path | None, str | None]:
    """Find a texture inside the model folder. Returns (path, None) or (None, reason)."""
    text = reference.strip().replace("\\", "/")
    if not text or "\0" in text:
        return None, "empty or invalid path"
    parts: list[str] = []
    if text.startswith("/") or re.match(r"[A-Za-z]:", text):
        return None, "path points outside the model folder"
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if not parts:
                return None, "path points outside the model folder"
            parts.pop()
        else:
            parts.append(part)
    current = folder
    for part in parts:
        try:
            entries = list(current.iterdir())
        except OSError:
            return None, "file not found"
        key = norm_name(part)
        match = (
            [e for e in entries if e.name == part]
            or [e for e in entries if norm_name(e.name) == key]
            or [e for e in entries if key in _name_keys(e.name)]
        )
        if not match:
            return None, "file not found"
        current = min(match)
    if not current.is_file():
        return None, "not a file"
    if folder.resolve() not in current.resolve().parents:  # a link to somewhere else
        return None, "path points outside the model folder"
    return current, None


class Textures:
    """Embeds each used texture once."""

    def __init__(self, folder: Path, names: list[str], buffer: Any, report: dict[str, Any]) -> None:
        self.folder, self.names, self.buffer = folder, names, buffer
        self.images: list[dict[str, Any]] = []
        self.clamped: set[int] = set()
        self.known: dict[int, tuple[int | None, Any]] = {}
        self.by_path: dict[Path, tuple[int | None, Any]] = {}
        self.log = report["textures"] = {"embedded": [], "converted_to_png": [], "missing": []}

    def get(self, index: int) -> tuple[int | None, Any]:
        """Return (glTF texture index, alpha). Alpha is rows, None (opaque) or "unknown"."""
        if index < 0:
            return None, None
        if index not in self.known:
            self.known[index] = self._load(self.names[index])
        return self.known[index]

    def _load(self, name: str) -> tuple[int | None, Any]:
        path, reason = find_texture(self.folder, name)
        if path is None:
            self.log["missing"].append({"path": name, "reason": reason})
            return None, None
        if path in self.by_path:
            return self.by_path[path]
        data = path.read_bytes()
        kind = image_png.sniff(data, path.name)
        try:
            if kind not in ("png", "jpeg"):
                data = image_png.to_png(data, kind)
                self.log["converted_to_png"].append({"path": name, "from": kind})
                kind = "png"
        except image_png.ImageError as exc:
            self.log["missing"].append({"path": name, "reason": str(exc)})
            self.by_path[path] = (None, None)
            return None, None
        alpha = None
        if kind == "png":
            try:
                alpha = image_png.png_alpha(data)
            except image_png.ImageError as exc:
                alpha = "unknown"
                self.log.setdefault("alpha_not_read", []).append({"path": name, "reason": str(exc)})
        self.images.append(
            {"name": path.stem, "mimeType": f"image/{kind}", "bufferView": self.buffer.view(data)}
        )
        self.log["embedded"].append(name)
        self.by_path[path] = (len(self.images) - 1, alpha)
        return self.by_path[path]

    def add_png(self, name: str, data: bytes, clamp: bool) -> int:
        if clamp:
            self.clamped.add(len(self.images))
        self.images.append({"name": name, "mimeType": "image/png", "bufferView": self.buffer.view(data)})
        return len(self.images) - 1

    def pixels(self, index: int) -> tuple[list[bytes] | None, str | None]:
        """Return (RGB rows, None) or (None, reason) without embedding the image."""
        path, reason = find_texture(self.folder, self.names[index])
        if path is None:
            return None, reason
        data = path.read_bytes()
        try:
            return image_png.read_rgb(data, image_png.sniff(data, path.name)), None
        except image_png.ImageError as exc:
            return None, str(exc)


def _alpha_mode(alpha, uvs, triangles: list[int]) -> str:
    """Choose the glTF alpha mode from the texels a material really uses.

    MMD blends everything in material order. glTF viewers sort blended surfaces
    whole objects, so blending is used only where half-transparent texels are
    visible; a plain cut-out becomes MASK.
    """
    if alpha is None:
        return "OPAQUE"
    if alpha == "unknown":
        return "BLEND"
    width, height, rows = alpha
    seen = [0, 0, 0]  # clear, half, solid
    for k in range(0, len(triangles), 3):
        (ax, ay), (bx, by), (cx, cy) = (uvs[i] for i in triangles[k : k + 3])
        area = abs((bx - ax) * (cy - ay) - (cx - ax) * (by - ay)) * width * height / 2
        steps = min(12, 2 + int(math.sqrt(area) / 6))
        for i in range(steps + 1):
            for j in range(steps + 1 - i):
                u = ax + ((bx - ax) * i + (cx - ax) * j) / steps
                v = ay + ((by - ay) * i + (cy - ay) * j) / steps
                value = rows[int((v % 1.0) * height) % height][int((u % 1.0) * width) % width]
                seen[0 if value < 16 else 1 if value < 240 else 2] += 1
    total = sum(seen) or 1
    if seen[0] + seen[1] < 0.001 * total:
        return "OPAQUE"
    return "MASK" if seen[1] < 0.1 * total and seen[1] < seen[0] else "BLEND"

def _linear(value: float) -> float:
    value = min(1.0, max(0.0, value))
    return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4


def _srgb(value: float) -> float:
    return value * 12.92 if value <= 0.0031308 else 1.055 * value ** (1 / 2.4) - 0.055


def fit_toon(ramp: Sequence[Sequence[int]]) -> dict[str, Any]:
    """Fit MToon's two colours and one border to a toon ramp (sRGB 0-255, lit end first).

    Colours come back as sRGB 0-1. ``error`` is the RMS difference in sRGB units
    of 0-1. Every step of dot(normal, light) covers the same area of a sphere, so
    all rows have the same weight.
    """
    count = len(ramp)
    rows = [[_linear(c / 255) for c in row] for row in ramp]
    if all(max(c) - min(c) <= 3 for c in zip(*ramp)):
        mean = [_srgb(sum(c) / count) for c in zip(*rows)]
        return {"lit": mean, "shade": mean, "shift": 0.0, "toony": 0.9, "error": 0.0}
    angle = [1 - (2 * k + 1) / count for k in range(count)]
    best = None
    for half in (0.02, 0.05, 0.1, 0.2, 0.3, 0.45, 0.65, 0.85, 1.0):
        for step in range(-16, 17):
            centre = step / 16
            mix = [min(1.0, max(0.0, (a - centre + half) / (2 * half))) for a in angle]
            m, mm = sum(mix), sum(t * t for t in mix)
            det = count * mm - m * m
            if det < 1e-6:
                continue
            total, ends = 0.0, []
            for channel in zip(*rows):
                c, cm = sum(channel), sum(a * t for a, t in zip(channel, mix))
                shade = min(1.0, max(0.0, (c * mm - cm * m) / det))
                lit = min(1.0, max(0.0, (c * mm - cm * m) / det + (count * cm - c * m) / det))
                ends.append((lit, shade))
                total += sum((_srgb(a) - _srgb(shade + (lit - shade) * t)) ** 2 for a, t in zip(channel, mix))
            if best is None or total < best[0] - 1e-9:
                best = (total, ends, 0.0 - centre, 1 - half)
    total, ends, shift, toony = best
    return {
        "lit": [_srgb(a) for a, _ in ends],
        "shade": [_srgb(b) for _, b in ends],
        "shift": shift,
        "toony": round(toony, 4),
        "error": math.sqrt(total / count / 3),
    }


class MaterialBuilder:
    """Builds the glTF materials of one model. ``finish`` must run after the last one."""

    def __init__(self, model: px.PmxModel, textures: Textures, report: dict[str, Any]) -> None:
        self.model, self.textures = model, textures
        self.rules = json.loads(RULES_PATH.read_text(encoding="utf-8"))
        self.materials: list[dict[str, Any]] = []
        self.fitted: list[dict[str, Any]] = []  # toon of each material
        self.toons: dict[int, dict[str, Any] | None] = {}
        self.left = {"sphere_textures": [], "toon": []}
        self.log = report["materials"] = {
            "toon": {}, "sphere_added": [], "outline": [], "outline_width_textures": {},
            "translucent_outline_thinned": [], "draw_order_shared": [],
            "blended_for_a_morph": [],
        }

    def _toon(self, material: px.PmxMaterial) -> dict[str, Any]:
        plain = {"lit": [1.0] * 3, "shade": [1.0] * 3, "shift": 0.0, "toony": 0.9, "error": 0.0}
        if material.shared_toon:
            name = f"toon{material.toon + 1:02d}"
            entry = self.rules["shared_toons"].get(name)
            if entry is None:
                self.left["toon"].append({"material": material.name, "toon": name, "reason": "unknown shared toon"})
                return plain
            fitted = {**entry, "lit": [c / 255 for c in entry["lit"]], "shade": [c / 255 for c in entry["shade"]]}
        elif material.toon < 0:
            return plain
        else:
            name = self.model.textures[material.toon]
            if material.toon not in self.toons:
                rows, reason = self.textures.pixels(material.toon)
                self.toons[material.toon] = fit_toon([row[:3] for row in rows]) if rows else reason
            fitted = self.toons[material.toon]
            if isinstance(fitted, str):
                self.left["toon"].append({"material": material.name, "toon": name, "reason": fitted})
                return plain
        self.log["toon"][material.name] = {"toon": name, "fit_error": round(fitted["error"], 4)}
        return fitted

    def _outline(self, material: px.PmxMaterial, triangles: list[int]) -> dict[str, Any]:
        width = material.edge_size * self.rules["edge"]["screen_height_ratio"]
        scales = self.model.edge_scales
        used = set(triangles)
        top = max((scales[v] for v in used), default=0.0)
        alpha = min(1.0, max(0.0, material.edge_color[3]))
        if not material.flags & px.MATERIAL_EDGE or width * top * alpha <= 0:
            return {}
        if alpha < 1:  # an MToon outline has no opacity of its own
            self.log["translucent_outline_thinned"].append(material.name)
        out: dict[str, Any] = {
            "outlineWidthMode": "screenCoordinates",
            "outlineWidthFactor": round(width * top * alpha, 7),
            "outlineColorFactor": [round(_linear(c), 6) for c in material.edge_color[:3]],
            "outlineLightingMixFactor": 0.0,
        }
        if min(scales[v] for v in used) < top * 0.99:
            image, wrong, clamp = self._width_image(triangles, {v: scales[v] / top for v in used})
            out["outlineWidthMultiplyTexture"] = {
                "index": self.textures.add_png(f"{material.name}_outline_width", image, clamp)
            }
            self.log["outline_width_textures"][material.name] = {"vertices_off_by_a_tenth": wrong}
        self.log["outline"].append(material.name)
        return out

    def _width_image(self, triangles: list[int], scale: dict[int, float]) -> tuple[bytes, int, bool]:
        """Draw per-vertex widths into UV space.

        Returns the PNG, how many vertices miss their width, and whether to clamp the edges.
        """
        size, uvs = MASK_SIZE, self.model.uvs
        grid = bytearray(b"\xff" * (size * size))

        # Inside 0..1 the far edge (exactly 1) must not wrap around to the near one.
        inside = all(0 <= c <= 1 for v in scale for c in uvs[v])

        def texel(v: int) -> int:
            x, y = (min(size - 1, int(c * size)) if inside else int(c * size) % size for c in uvs[v])
            return y * size + x

        for k in range(0, len(triangles), 3):
            corners = triangles[k : k + 3]
            (ax, ay), (bx, by), (cx, cy) = ((uvs[v][0] * size, uvs[v][1] * size) for v in corners)
            wa, wb, wc = (scale[v] for v in corners)
            steps = min(size, int(max(abs(bx - ax), abs(by - ay), abs(cx - ax), abs(cy - ay), abs(cx - bx), abs(cy - by)))) + 1
            for i in range(steps + 1):
                for j in range(steps + 1 - i):
                    p, q = i / steps, j / steps
                    x = int(ax + (bx - ax) * p + (cx - ax) * q)
                    y = int(ay + (by - ay) * p + (cy - ay) * q)
                    x, y = (min(size - 1, x), min(size - 1, y)) if inside else (x % size, y % size)
                    grid[y * size + x] = round(255 * (wa + (wb - wa) * p + (wc - wa) * q))
        # Outlines are moved per vertex, so the texel under each vertex matters most.
        for v, value in scale.items():
            grid[texel(v)] = round(255 * value)
        wrong = sum(abs(grid[texel(v)] / 255 - value) > 0.1 for v, value in scale.items())
        rows = [bytes(c for g in grid[y * size : (y + 1) * size] for c in (g, g, g)) for y in range(size)]
        return image_png.write_png(size, size, 3, rows), wrong, inside

    @staticmethod
    def _colours(diffuse, ambient, toon: dict[str, Any]) -> tuple[list[float], list[float]]:
        """Lit colour with opacity, and shade colour."""
        lit = [min(1.0, max(0.0, a + d * MMD_LIGHT)) for a, d in zip(ambient, diffuse)]
        base, shade = (
            [round(_linear(c) * _linear(t), 6) for c, t in zip(lit, toon[key])] for key in ("lit", "shade")
        )
        return base + [round(min(1.0, max(0.0, diffuse[3])), 6)], shade

    def morph_binds(self, changes: list[tuple[tuple, float]]) -> tuple[list[dict[str, Any]], list[str]]:
        """Material morph entries as VRM expression binds. Also returns what they cannot carry."""
        values: dict[int, list[float]] = {}
        lost = set()
        for (target, add, *factors), rate in changes:
            for index in range(len(self.materials)) if target < 0 else (target,):
                m = self.model.materials[index]
                now = values.setdefault(index, [*m.diffuse, *m.ambient, *m.edge_color[:3]])
                used = (*factors[0:4], *factors[8:11], *factors[11:14])
                for k, f in enumerate(used):
                    now[k] = now[k] + f * rate if add else now[k] * (1 + (f - 1) * rate)
            still = 0.0 if add else 1.0
            for name, part in (("highlight", factors[4:8]), ("outline opacity or width", factors[14:16]),
                               ("texture, sphere or toon tint", factors[16:28])):
                if any(f != still for f in part):
                    lost.add(name)
        binds = []
        for index, now in sorted(values.items()):
            out, material = self.materials[index], self.model.materials[index]
            mtoon = out["extensions"]["VRMC_materials_mtoon"]
            base, shade = self._colours(now[0:4], now[4:7], self.fitted[index])
            edge = [round(_linear(min(1.0, max(0.0, c))), 6) for c in now[7:10]]
            for kind, new, old in (
                ("color", base, out["pbrMetallicRoughness"]["baseColorFactor"]),
                ("shadeColor", shade, mtoon["shadeColorFactor"]),
                ("outlineColor", edge, mtoon.get("outlineColorFactor", edge)),
            ):
                if new != old:
                    binds.append({"material": index, "type": kind, "targetValue": new if len(new) == 4 else [*new, 1.0]})
            if base[3] < 1 and out.get("alphaMode") != "BLEND":
                out["alphaMode"] = "BLEND"
                out.pop("alphaCutoff", None)
                mtoon["transparentWithZWrite"] = True
                self.log["blended_for_a_morph"].append(material.name)
        return binds, sorted(lost)

    def add(self, material: px.PmxMaterial, triangles: list[int]) -> None:
        texture, alpha = self.textures.get(material.texture)
        toon = self._toon(material)
        self.fitted.append(toon)
        base, shade = self._colours(material.diffuse, material.ambient, toon)
        opacity = base[3]
        pbr: dict[str, Any] = {
            "baseColorFactor": base,
            "metallicFactor": 0.0,
            "roughnessFactor": 1.0,
        }
        mtoon: dict[str, Any] = {
            "specVersion": "1.0",
            "shadeColorFactor": shade,
            "shadingShiftFactor": toon["shift"],
            "shadingToonyFactor": toon["toony"],
            "giEqualizationFactor": 1.0,  # MMD's ambient light has no direction
        }
        if texture is not None:
            pbr["baseColorTexture"] = {"index": texture}
            mtoon["shadeMultiplyTexture"] = {"index": texture}
        if material.sphere_mode and material.sphere_texture >= 0:
            sphere = self.textures.get(material.sphere_texture)[0] if material.sphere_mode == 2 else None
            if sphere is not None:
                mtoon["matcapTexture"] = {"index": sphere}
                self.log["sphere_added"].append(material.name)
            else:
                self.left["sphere_textures"].append({
                    "material": material.name,
                    "texture": self.model.textures[material.sphere_texture],
                    "mode": {1: "multiply", 2: "add", 3: "sub-texture"}.get(material.sphere_mode, material.sphere_mode),
                })
        mtoon.update(self._outline(material, triangles))
        out: dict[str, Any] = {
            "name": material.name or material.name_en or f"material_{len(self.materials)}",
            "pbrMetallicRoughness": pbr,
            "extensions": {"VRMC_materials_mtoon": mtoon},
        }
        mode = "BLEND" if opacity < 1.0 else _alpha_mode(alpha, self.model.uvs, triangles)
        if mode != "OPAQUE":
            out["alphaMode"] = mode
        if mode == "BLEND":
            # A fully hidden material must not hide what is behind it.
            mtoon["transparentWithZWrite"] = opacity > 0
        if material.flags & px.MATERIAL_DOUBLE_SIDED or opacity < 1.0:  # MMD shows both sides then
            out["doubleSided"] = True
        self.materials.append(out)

    def finish(self) -> None:
        """Number the blended materials so that they are drawn in file order."""
        for depth in (True, False):
            group = [
                m for m in self.materials
                if m["extensions"]["VRMC_materials_mtoon"].get("transparentWithZWrite") is depth
            ]
            for k, material in enumerate(group):
                slot = k if len(group) <= 10 else k * 10 // len(group)
                material["extensions"]["VRMC_materials_mtoon"]["renderQueueOffsetNumber"] = (
                    slot if depth else slot - min(9, len(group) - 1)
                )
            if len(group) > 10:  # only ten steps exist
                self.log["draw_order_shared"] += [m["name"] for m in group]
