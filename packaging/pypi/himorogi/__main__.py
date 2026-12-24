"""Console entry point: puts the bundled core on ``sys.path`` and runs its CLI.

The core modules import each other by flat name (they also run as plain files
in Pyodide), so they live in the private ``_core`` directory instead of being
installed as top-level modules.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Sequence

from himorogi import __version__


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    for stream in (sys.stdout, sys.stderr):
        # Names in a model may not exist in the console's code page.
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    if args in (["--version"], ["-V"]):
        print(f"himorogi {__version__}")
        return 0
    if not getattr(sys, "frozen", False):
        sys.path.insert(0, str(Path(__file__).resolve().parent / "_core"))
    import himorogi_cli

    return himorogi_cli.main(args)


if __name__ == "__main__":
    raise SystemExit(main())
