# Himorogi

Himorogi is a command-line tool for VRM conversion workflows. It reads and
writes `.vrm` / `.glb` files and glTF JSON, never modifies the input file, and
writes a report of what was converted, changed or could not be mapped.

```
npm install -g himorogi
himorogi lint avatar.vrm
himorogi version avatar.vrm -o avatar-vrm1.vrm --to 1.0 -r report.json
himorogi verify avatar-vrm1.vrm
```

This package bundles standalone binaries of the
[Python package](https://pypi.org/project/himorogi/), so Python is not needed.
On a platform without a bundled binary, use `pip install himorogi`.

`himorogi --help` lists the commands.

## License

MIT. The binaries include the Python runtime; see `PYTHON-LICENSE.txt` next to
each binary.
