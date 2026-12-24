"""Build the standalone binary for the platform this runs on (needs PyInstaller).

    python packaging/npm/build_binary.py

Writes packaging/npm/vendor/<platform>-<arch>/, named as Node names them, plus
packaging/npm/LICENSE. PyInstaller cannot cross-compile: run this once on each
platform to support, then collect the vendor/ directories in one place.
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
CORE = REPO / "web-viewer" / "py-core"
PYPI = REPO / "packaging" / "pypi"

ARCHES = {"amd64": "x64", "x86_64": "x64", "arm64": "arm64", "aarch64": "arm64"}
# Standard-library parts the core never uses. OpenSSL-backed ones are left out
# so that the binary carries no OpenSSL; hashlib falls back to its own code.
EXCLUDES = ("ssl", "_ssl", "_hashlib", "tkinter", "unittest", "sqlite3", "bz2", "lzma")


def python_license() -> Path:
    base = Path(sys.base_prefix)
    lib = Path(os.__file__).resolve().parent
    for path in (base / "LICENSE.txt", base / "LICENSE", lib / "LICENSE.txt"):
        if path.is_file():
            return path
    raise SystemExit(
        f"Python's LICENSE.txt was not found under {base}; it has to ship with the "
        "binary. Build with an interpreter that includes it (python.org or uv)."
    )


def main() -> int:
    arch = ARCHES.get(platform.machine().lower())
    if arch is None or sys.platform not in ("win32", "darwin", "linux"):
        raise SystemExit(f"Unsupported build platform: {sys.platform} {platform.machine()}")
    key = f"{sys.platform}-{arch}"
    exe = "himorogi.exe" if sys.platform == "win32" else "himorogi"
    license_path = python_license()

    sys.path.insert(0, str(PYPI))
    from himorogi import __version__

    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        command = [
            sys.executable, "-m", "PyInstaller", "--onefile", "--console",
            "--noconfirm", "--clean", "--noupx", "--log-level", "WARN",
            "--name", "himorogi",
            "--distpath", str(work / "dist"),
            "--workpath", str(work / "build"),
            "--specpath", str(work),
            "--paths", str(PYPI),
            "--paths", str(CORE),
            "--hidden-import", "himorogi_cli",
            "--add-data", f"{CORE / 'rules'}{os.pathsep}rules",
        ]
        for name in EXCLUDES:
            command += ["--exclude-module", name]
        command.append(str(PYPI / "himorogi" / "__main__.py"))
        subprocess.run(command, check=True)

        built = work / "dist" / exe
        out = subprocess.run(
            [str(built), "--version"], check=True, capture_output=True, text=True
        ).stdout.strip()
        if out != f"himorogi {__version__}":
            raise SystemExit(f"Unexpected --version output from the binary: {out!r}")

        target = HERE / "vendor" / key
        shutil.rmtree(target, ignore_errors=True)
        target.mkdir(parents=True)
        shutil.copy2(built, target / exe)

    shutil.copyfile(license_path, target / "PYTHON-LICENSE.txt")
    (target / "VERSION").write_text(__version__ + "\n", encoding="utf-8")
    shutil.copyfile(REPO / "LICENSE", HERE / "LICENSE")
    size = (target / exe).stat().st_size / 1_000_000
    print(f"{target / exe} ({size:.1f} MB, {out})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
