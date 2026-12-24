"""Run an installed himorogi command through a small conversion (synthetic data).

    python packaging/smoke_test.py path/to/himorogi
    python packaging/smoke_test.py node packaging/npm/cli.js
"""

from __future__ import annotations

import json
import re
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent


def make_vrm(path: Path) -> None:
    """Write a one-triangle VRM 1.0 GLB whose mesh has three morph targets."""
    names = ["smile", "怒り", "Default hair"]
    blob = struct.pack("<9f", 0, 0, 0, 1, 0, 0, 0, 1, 0)
    gltf = {
        "asset": {"version": "2.0"},
        "extensionsUsed": ["VRMC_vrm"],
        "extensions": {"VRMC_vrm": {"specVersion": "1.0", "humanoid": {"humanBones": {}}}},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"name": "顔", "mesh": 0}],
        "meshes": [
            {
                "name": "顔",
                "primitives": [
                    {
                        "attributes": {"POSITION": 0},
                        "material": 0,
                        "targets": [{"POSITION": 0} for _ in names],
                    }
                ],
                "extras": {"targetNames": names},
            }
        ],
        "materials": [{"name": "肌", "pbrMetallicRoughness": {"baseColorFactor": [1, 0.8, 0.7, 1]}}],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3",
             "min": [0, 0, 0], "max": [1, 1, 0]}
        ],
        "bufferViews": [{"buffer": 0, "byteLength": len(blob)}],
        "buffers": [{"byteLength": len(blob)}],
    }
    text = json.dumps(gltf, ensure_ascii=False).encode("utf-8")
    text += b" " * (-len(text) % 4)
    body = struct.pack("<II", len(text), 0x4E4F534A) + text
    body += struct.pack("<II", len(blob), 0x004E4942) + blob
    path.write_bytes(struct.pack("<4sII", b"glTF", 2, 12 + len(body)) + body)


def read_json(path: Path) -> dict:
    data = path.read_bytes()
    return json.loads(data[20 : 20 + struct.unpack_from("<I", data, 12)[0]])


def main() -> int:
    command = sys.argv[1:]
    if not command:
        raise SystemExit(__doc__)
    init = (HERE / "pypi" / "himorogi" / "__init__.py").read_text(encoding="utf-8")
    version = re.search(r'__version__ = "([^"]+)"', init).group(1)
    # Resolve files given as arguments: the command runs in another directory.
    command = [str(Path(c).resolve()) if Path(c).is_file() else c for c in command]

    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp) / "作業 フォルダ"
        work.mkdir()

        def run(*args: str, expect: int = 0) -> str:
            done = subprocess.run([*command, *args], cwd=work, capture_output=True)
            out = (done.stdout + done.stderr).decode("utf-8", "replace")
            if done.returncode != expect:
                raise SystemExit(f"{args}: exit {done.returncode}, expected {expect}\n{out}")
            print(f"ok  himorogi {' '.join(args)} -> {done.returncode}")
            return out

        source = work / "入力.vrm"
        make_vrm(source)
        before = source.read_bytes()

        assert run("--version").strip() == f"himorogi {version}"
        run("lint", source.name)
        run("expressions", source.name, "-o", "a.vrm")
        run("mtoon", "a.vrm", "-o", "b.vrm")
        run("version", "b.vrm", "-o", "c.vrm", "--to", "0.x", "-r", "report.json")
        run("verify", "c.vrm")
        run("lint", "missing.vrm", expect=2)

        assert source.read_bytes() == before, "the input file was modified"
        presets = read_json(work / "a.vrm")["extensions"]["VRMC_vrm"]["expressions"]["preset"]
        assert set(presets) == {"happy", "angry"}, sorted(presets)
        out = read_json(work / "c.vrm")["extensions"]["VRM"]
        binds = {
            g["presetName"]: g["binds"]
            for g in out["blendShapeMaster"]["blendShapeGroups"] if g.get("binds")
        }
        assert binds["joy"] == [{"mesh": 0, "index": 0, "weight": 100.0}], binds
        material = read_json(work / "b.vrm")["materials"][0]
        assert "VRMC_materials_mtoon" in material["extensions"], material
        assert (work / "report.json").is_file()
    print("smoke test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
