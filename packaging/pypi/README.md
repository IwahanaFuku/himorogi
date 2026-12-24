# Himorogi

Himorogi is a command-line tool for VRM conversion workflows. It reads and
writes `.vrm` / `.glb` files and glTF JSON, never modifies the input file, and
writes a report of what was converted, changed or could not be mapped.

```
pip install himorogi
himorogi lint avatar.vrm
himorogi version avatar.vrm -o avatar-vrm1.vrm --to 1.0 -r report.json
himorogi verify avatar-vrm1.vrm
```

Python 3.10 or later. No other dependencies.

## Commands

| Command | What it does |
|---|---|
| `lint` | Quality diagnostics (read-only) |
| `verify` | Reference integrity check after a conversion (read-only) |
| `convert` | Material conversion from a rule table (default: lilToon to MToon) |
| `batch` | `convert` over a directory of glTF JSON files |
| `mtoon` | Standard glTF materials to VRM 1.0 MToon |
| `expressions`, `expressions-v0` | Map morph names to VRM 1.0 / 0.x expression presets |
| `expression-fill` | Synthesize missing VRM 1.0 expression presets |
| `springbone`, `skirt-collider` | Generate SpringBone settings and skirt colliders |
| `annotate` | Generate firstPerson annotations and body colliders |
| `twist` | Generate twist bones |
| `version` | Convert between VRM 0.x and VRM 1.0 (MToon material settings are kept as they are and reported, not converted) |

`himorogi <command> --help` lists the options. Exit codes: 0 success, 1 the
command finished but reported issues, 2 invalid input or arguments.

PMX input is not part of this release.

## License

MIT
