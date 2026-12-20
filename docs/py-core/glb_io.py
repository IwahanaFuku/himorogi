"""GLB 2.0 binary container read/write layer for Himorogi (.vrm / .glb I/O).

This module decomposes and reassembles binary glTF 2.0 (GLB) containers—the
on-disk format used by ``.vrm`` and ``.glb`` files—so that existing Himorogi
dict-level glTF/VRM conversion modules can operate on real ``.vrm`` files
without modifying those conversion modules.

Scope and Guarantees
--------------------
- **GLB 2.0 validation**: Verifies the 12-byte GLB header (magic ``glTF``,
  version ``2``, exact total byte length, 4-byte alignment) and every chunk
  header/payload boundary (4-byte alignment, JSON chunk first, no duplicate
  JSON/BIN chunks, BIN chunk second when present, strict UTF-8 & RFC 8259 JSON
  without NaN/Infinity).
- **Single embedded-buffer GLB only**: Supports JSON-only GLBs (no ``buffers``
  / no BIN chunk) and single embedded-BIN-chunk GLBs (``len(buffers) == 1``
  with no ``uri``). External URI buffers, data-URI buffers, and multi-buffer
  GLBs are rejected with explicit error messages.
- **Opaque BIN preservation & strict byteLength checking**: Dict-only
  transforms never receive or modify the BIN chunk. Any mismatch between
  ``buffers[0].byteLength`` and the actual BIN chunk length (or non-zero
  trailing BIN padding bytes) raises ``GlbBufferError`` instead of silently
  patching ``byteLength``.
- **Byte-identical unmodified round-trip**: ``parse_glb`` returns a
  ``GlbJsonDict`` (a standard ``dict`` subclass) retaining the exact original
  JSON chunk bytes alongside an immutable structural snapshot. When passed to
  ``build_glb`` without modification, the original JSON bytes are reused so
  ``build_glb(*parse_glb(data)) == data`` holds byte-for-byte (for valid GLBs
  without unknown chunks). Any modification anywhere in the dict invalidates
  the snapshot and triggers fresh compact UTF-8 JSON serialization padded with
  ASCII space (``0x20``) to a 4-byte boundary.
- **Unknown chunks**: Not preserved on output; their metadata is recorded in
  ``GlbParseResult.unknown_chunks`` and attached to stage reports when present.
- **Non-destructive**: Input dicts are never mutated; ``write_glb_file``
  validates and builds the complete GLB in memory before writing to disk so no
  output file is created on error.

Standard library only; no network access.
"""

from __future__ import annotations

import copy
import json
import math
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

# ---------------------------------------------------------------------------
# GLB 2.0 binary container constants
# ---------------------------------------------------------------------------

GLB_MAGIC: bytes = b"glTF"
GLB_MAGIC_UINT32: int = 0x46546C67
GLB_VERSION: int = 2
GLB_HEADER_SIZE: int = 12
GLB_CHUNK_HEADER_SIZE: int = 8

CHUNK_TYPE_JSON: int = 0x4E4F534A  # b"JSON"
CHUNK_TYPE_BIN: int = 0x004E4942   # b"BIN\x00"

JSON_PADDING_BYTE: bytes = b" "     # 0x20
BIN_PADDING_BYTE: bytes = b"\x00"   # 0x00
MAX_UINT32: int = 0xFFFFFFFF

GLB_EXTENSIONS: tuple[str, ...] = (".vrm", ".glb")


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class GlbError(ValueError):
    """Base exception for GLB container parsing, validation, and building."""


class GlbFormatError(GlbError):
    """Raised on malformed GLB header, chunk framing, alignment, UTF-8, or JSON."""


class GlbBufferError(GlbError):
    """Raised on unsupported buffer layouts or buffers[0].byteLength / BIN mismatches."""


class GlbSerializationError(GlbError):
    """Raised when glTF JSON cannot be serialized or exceeds GLB size limits."""


# ---------------------------------------------------------------------------
# Alignment, JSON snapshot, and round-trip preservation helpers
# ---------------------------------------------------------------------------


def _padded_length_4(length: int) -> int:
    """Return the smallest multiple of 4 greater than or equal to ``length``."""
    return (length + 3) & ~3


def _pad_to_4(data: bytes, pad_byte: bytes) -> bytes:
    """Pad ``data`` with ``pad_byte`` to a 4-byte boundary."""
    rem = len(data) % 4
    if rem == 0:
        return data
    return data + (pad_byte * (4 - rem))


def _reject_json_constant(token: str) -> Any:
    raise GlbFormatError(
        f"Invalid JSON constant {token!r} in GLB JSON chunk (NaN/Infinity are not valid JSON)."
    )


def _freeze_json_value(value: Any) -> Any:
    """Create an immutable structural snapshot preserving key order, types, and -0.0 sign."""
    if isinstance(value, Mapping):
        return ("dict", tuple((k, _freeze_json_value(v)) for k, v in value.items()))
    if isinstance(value, list):
        return ("list", tuple(_freeze_json_value(item) for item in value))
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, int):
        return ("int", value)
    if isinstance(value, float):
        return ("float", value, math.copysign(1.0, value))
    if isinstance(value, str):
        return ("str", value)
    if value is None:
        return ("none", None)
    return ("other", type(value), value)


def _matches_frozen(value: Any, frozen: Any) -> bool:
    """Return True iff ``value`` matches ``frozen`` in exact structure, key order, and types."""
    if not isinstance(frozen, tuple) or not frozen:
        return False
    tag = frozen[0]
    if tag == "dict":
        if not isinstance(value, Mapping):
            return False
        entries = frozen[1]
        if len(value) != len(entries):
            return False
        for (k, v), (fk, fv) in zip(value.items(), entries):
            if type(k) is not type(fk) or k != fk:
                return False
            if not _matches_frozen(v, fv):
                return False
        return True
    if tag == "list":
        if type(value) is not list:
            return False
        items = frozen[1]
        if len(value) != len(items):
            return False
        return all(_matches_frozen(a, b) for a, b in zip(value, items))
    if tag == "bool":
        return type(value) is bool and value == frozen[1]
    if tag == "int":
        return type(value) is int and value == frozen[1]
    if tag == "float":
        if type(value) is not float or math.isnan(value):
            return False
        return value == frozen[1] and math.copysign(1.0, value) == frozen[2]
    if tag == "str":
        return type(value) is str and value == frozen[1]
    if tag == "none":
        return value is None
    if tag == "other":
        return type(value) is frozen[1] and value == frozen[2]
    return False


class GlbJsonDict(dict):
    """A ``dict`` subclass carrying original JSON chunk bytes for byte-identical round-trips.

    Behaves as a normal Python ``dict`` everywhere. When unmodified relative to
    the immutable parse-time snapshot, ``build_glb`` reuses the exact original
    JSON chunk bytes; any mutation anywhere in the tree invalidates the cache
    and causes ``build_glb`` to serialize freshly.
    """

    def __init__(
        self,
        mapping: Mapping[str, Any] = (),
        *,
        _raw_json_bytes: bytes | None = None,
        _frozen_snapshot: Any = None,
    ) -> None:
        super().__init__(mapping)
        self._glb_raw_json_bytes = _raw_json_bytes
        self._glb_frozen_snapshot = _frozen_snapshot

    def __deepcopy__(self, memo: dict[int, Any]) -> GlbJsonDict:
        copied = GlbJsonDict(
            _raw_json_bytes=self._glb_raw_json_bytes,
            _frozen_snapshot=self._glb_frozen_snapshot,
        )
        memo[id(self)] = copied
        for k, v in self.items():
            copied[copy.deepcopy(k, memo)] = copy.deepcopy(v, memo)
        return copied

    def copy(self) -> GlbJsonDict:
        return GlbJsonDict(
            self,
            _raw_json_bytes=self._glb_raw_json_bytes,
            _frozen_snapshot=self._glb_frozen_snapshot,
        )


@dataclass(frozen=True)
class GlbParseResult:
    """Detailed result returned by :func:`parse_glb_detailed` and :func:`read_glb_file`."""

    gltf: GlbJsonDict
    bin_chunk: bytes | None
    unknown_chunks: tuple[dict[str, Any], ...]
    total_length: int
    json_chunk_length: int
    bin_chunk_length: int | None


# ---------------------------------------------------------------------------
# Buffer validation (single embedded-buffer GLB scope)
# ---------------------------------------------------------------------------


def _validate_single_embedded_buffer(
    gltf_dict: Mapping[str, Any],
    bin_chunk: bytes | None,
    *,
    require_aligned_bin: bool,
) -> None:
    """Validate that glTF ``buffers`` and ``bin_chunk`` match single embedded-buffer rules.

    Rules enforced:
    - JSON-only GLB (no ``buffers`` or ``buffers == []``): ``bin_chunk`` must be ``None``.
    - Single embedded-buffer GLB (``len(buffers) == 1``):
      - ``buffers[0]`` must be an object without ``uri``.
      - ``buffers[0].byteLength`` must be a non-negative integer.
      - ``bin_chunk`` must be present (not ``None``).
      - In ``parse_glb`` (``require_aligned_bin=True``): ``len(bin_chunk)`` must
        equal ``_padded_length_4(byteLength)`` and any 1..3 trailing padding
        bytes ``bin_chunk[byteLength:]`` must be ``0x00``.
      - In ``build_glb`` (``require_aligned_bin=False``): ``len(bin_chunk)`` must
        equal either ``byteLength`` (unpadded) or ``_padded_length_4(byteLength)``
        with all trailing padding bytes equal to ``0x00``.
    - Multi-buffer GLBs (``len(buffers) > 1``) and URI buffers are rejected.
    """
    buffers = gltf_dict.get("buffers")

    if buffers is None:
        if bin_chunk is not None:
            raise GlbBufferError(
                f"Buffer/BIN mismatch: GLB contains a BIN chunk ({len(bin_chunk)} bytes), "
                "but JSON has no 'buffers' definition."
            )
        return

    if not isinstance(buffers, list):
        raise GlbBufferError(
            f"Invalid glTF JSON: 'buffers' must be a list, got {type(buffers).__name__}."
        )

    if len(buffers) == 0:
        if bin_chunk is not None:
            raise GlbBufferError(
                f"Buffer/BIN mismatch: GLB contains a BIN chunk ({len(bin_chunk)} bytes), "
                "but JSON 'buffers' array is empty."
            )
        return

    if len(buffers) > 1:
        raise GlbBufferError(
            f"Unsupported GLB buffer layout: found {len(buffers)} buffers; "
            "only single embedded-buffer GLBs are supported."
        )

    buf0 = buffers[0]
    if not isinstance(buf0, Mapping):
        raise GlbBufferError(
            f"Invalid glTF JSON: buffers[0] must be an object, got {type(buf0).__name__}."
        )

    if "uri" in buf0:
        raise GlbBufferError(
            f"Unsupported GLB buffer: buffers[0] defines 'uri' ({buf0['uri']!r}); "
            "external URI and data-URI buffers are not supported "
            "(only single embedded BIN chunk GLBs are supported)."
        )

    if "byteLength" not in buf0:
        raise GlbBufferError(
            "Invalid glTF JSON: buffers[0] is missing required 'byteLength'."
        )

    byte_length = buf0["byteLength"]
    if isinstance(byte_length, bool) or not isinstance(byte_length, int) or byte_length < 0:
        raise GlbBufferError(
            "Invalid glTF JSON: buffers[0].byteLength must be a non-negative integer, "
            f"got {byte_length!r}."
        )

    if bin_chunk is None:
        raise GlbBufferError(
            f"Buffer/BIN mismatch: JSON declares buffers[0].byteLength={byte_length} "
            "(embedded buffer), but no BIN chunk is present."
        )

    actual_len = len(bin_chunk)
    expected_padded_len = _padded_length_4(byte_length)

    if require_aligned_bin:
        if actual_len != expected_padded_len:
            raise GlbBufferError(
                f"Buffer/BIN length mismatch: JSON buffers[0].byteLength={byte_length} "
                f"(4-byte aligned size {expected_padded_len}), "
                f"but actual BIN chunk length is {actual_len} bytes."
            )
        if actual_len > byte_length:
            trailing = bin_chunk[byte_length:]
            if any(b != 0 for b in trailing):
                raise GlbBufferError(
                    f"Buffer/BIN mismatch: JSON buffers[0].byteLength={byte_length}, "
                    f"but BIN chunk trailing bytes [{byte_length}:{actual_len}] contain "
                    f"non-zero data ({trailing!r}) instead of 0x00 padding."
                )
    else:
        if actual_len == byte_length:
            return
        if actual_len == expected_padded_len:
            trailing = bin_chunk[byte_length:]
            if any(b != 0 for b in trailing):
                raise GlbBufferError(
                    f"Buffer/BIN mismatch: JSON buffers[0].byteLength={byte_length}, "
                    f"but BIN chunk trailing bytes [{byte_length}:{actual_len}] contain "
                    f"non-zero data ({trailing!r}) instead of 0x00 padding."
                )
            return
        raise GlbBufferError(
            f"Buffer/BIN length mismatch: JSON buffers[0].byteLength={byte_length}, "
            f"but BIN chunk length is {actual_len} bytes."
        )


# ---------------------------------------------------------------------------
# Core public API: parse_glb / build_glb / convert_glb_bytes
# ---------------------------------------------------------------------------


def is_glb_path(path: str | Path) -> bool:
    """Return True if ``path`` has a GLB/VRM extension (``.vrm`` or ``.glb``, case-insensitive)."""
    return Path(path).suffix.lower() in GLB_EXTENSIONS


def parse_glb_detailed(data: bytes) -> GlbParseResult:
    """Parse and validate a GLB 2.0 byte stream, returning full structural details.

    Raises:
        GlbFormatError: On invalid header, lengths, chunk framing, UTF-8, or JSON.
        GlbBufferError: On unsupported multi-buffer / URI layouts or byteLength mismatch.
    """
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise GlbFormatError(
            f"GLB input must be bytes-like, got {type(data).__name__}."
        )
    raw = bytes(data)

    if len(raw) < GLB_HEADER_SIZE:
        raise GlbFormatError(
            f"Truncated GLB header: expected at least {GLB_HEADER_SIZE} bytes, got {len(raw)}."
        )

    magic, version, total_length = struct.unpack_from("<III", raw, 0)

    if magic != GLB_MAGIC_UINT32:
        raise GlbFormatError(
            f"Invalid GLB magic: expected b'glTF' (0x{GLB_MAGIC_UINT32:08X}), "
            f"got {raw[:4]!r} (0x{magic:08X})."
        )

    if version != GLB_VERSION:
        raise GlbFormatError(
            f"Unsupported GLB version: expected {GLB_VERSION}, got {version}."
        )

    if total_length < GLB_HEADER_SIZE:
        raise GlbFormatError(
            f"Invalid GLB header length: {total_length} (< {GLB_HEADER_SIZE})."
        )

    if total_length != len(raw):
        raise GlbFormatError(
            f"GLB length mismatch: header declares {total_length} bytes, "
            f"but actual data length is {len(raw)} bytes."
        )

    if total_length % 4 != 0:
        raise GlbFormatError(
            f"Invalid GLB total length: {total_length} is not 4-byte aligned."
        )

    if total_length == GLB_HEADER_SIZE:
        raise GlbFormatError(
            "GLB contains no chunks; a JSON chunk (chunk 0) is required."
        )

    offset = GLB_HEADER_SIZE
    chunk_index = 0
    raw_json_bytes: bytes | None = None
    parsed_json: dict[str, Any] | None = None
    bin_chunk: bytes | None = None
    unknown_chunks: list[dict[str, Any]] = []

    while offset < total_length:
        remaining = total_length - offset
        if remaining < GLB_CHUNK_HEADER_SIZE:
            raise GlbFormatError(
                f"Truncated chunk {chunk_index} header at offset {offset}: "
                f"need {GLB_CHUNK_HEADER_SIZE} bytes, only {remaining} remaining."
            )

        chunk_length, chunk_type = struct.unpack_from("<II", raw, offset)
        offset += GLB_CHUNK_HEADER_SIZE

        if chunk_length % 4 != 0:
            raise GlbFormatError(
                f"Invalid chunk {chunk_index} length: {chunk_length} is not 4-byte aligned."
            )

        payload_remaining = total_length - offset
        if chunk_length > payload_remaining:
            raise GlbFormatError(
                f"Truncated chunk {chunk_index} payload at offset {offset}: "
                f"chunk declares {chunk_length} bytes, only {payload_remaining} remaining."
            )

        chunk_data = raw[offset : offset + chunk_length]
        offset += chunk_length

        if chunk_index == 0:
            if chunk_type != CHUNK_TYPE_JSON:
                raise GlbFormatError(
                    f"First GLB chunk must be JSON (0x{CHUNK_TYPE_JSON:08X}), "
                    f"got 0x{chunk_type:08X}."
                )
            if chunk_length == 0:
                raise GlbFormatError("GLB JSON chunk is empty (0 bytes).")
            try:
                json_text = chunk_data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise GlbFormatError(
                    f"Invalid UTF-8 in GLB JSON chunk: {exc}"
                ) from exc
            try:
                loaded = json.loads(json_text, parse_constant=_reject_json_constant)
            except json.JSONDecodeError as exc:
                raise GlbFormatError(
                    f"Invalid JSON in GLB JSON chunk "
                    f"(line {exc.lineno}, col {exc.colno}): {exc.msg}"
                ) from exc
            if not isinstance(loaded, dict):
                raise GlbFormatError(
                    f"GLB JSON chunk root must be a JSON object, got {type(loaded).__name__}."
                )
            raw_json_bytes = chunk_data
            parsed_json = loaded
        else:
            if chunk_type == CHUNK_TYPE_JSON:
                raise GlbFormatError(
                    f"Duplicate JSON chunk found at chunk index {chunk_index}."
                )
            elif chunk_type == CHUNK_TYPE_BIN:
                if bin_chunk is not None:
                    raise GlbFormatError(
                        f"Duplicate BIN chunk found at chunk index {chunk_index}."
                    )
                if chunk_index != 1:
                    raise GlbFormatError(
                        f"BIN chunk must be the second chunk (index 1), "
                        f"found at chunk index {chunk_index}."
                    )
                bin_chunk = chunk_data
            else:
                tag_bytes = struct.pack("<I", chunk_type)
                tag_ascii = "".join(
                    chr(b) if 32 <= b <= 126 else "." for b in tag_bytes
                )
                unknown_chunks.append(
                    {
                        "chunk_index": chunk_index,
                        "chunk_type": chunk_type,
                        "chunk_type_hex": f"0x{chunk_type:08X}",
                        "chunk_type_ascii": tag_ascii,
                        "byte_length": chunk_length,
                    }
                )

        chunk_index += 1

    assert parsed_json is not None and raw_json_bytes is not None

    _validate_single_embedded_buffer(
        parsed_json,
        bin_chunk,
        require_aligned_bin=True,
    )

    gltf_obj = GlbJsonDict(
        parsed_json,
        _raw_json_bytes=raw_json_bytes,
        _frozen_snapshot=_freeze_json_value(parsed_json),
    )

    return GlbParseResult(
        gltf=gltf_obj,
        bin_chunk=bin_chunk,
        unknown_chunks=tuple(unknown_chunks),
        total_length=total_length,
        json_chunk_length=len(raw_json_bytes),
        bin_chunk_length=len(bin_chunk) if bin_chunk is not None else None,
    )


def parse_glb(data: bytes) -> tuple[dict[str, Any], bytes | None]:
    """Parse a GLB 2.0 binary payload into ``(gltf_dict, bin_chunk)``.

    Args:
        data: Raw GLB bytes.

    Returns:
        A ``(gltf_dict, bin_chunk)`` tuple where ``gltf_dict`` is a ``dict``
        (``GlbJsonDict``) representing the glTF JSON chunk and ``bin_chunk`` is
        the opaque BIN chunk ``bytes`` or ``None`` if no BIN chunk is present.
    """
    result = parse_glb_detailed(data)
    return result.gltf, result.bin_chunk


def build_glb(
    gltf_dict: Mapping[str, Any],
    bin_chunk: bytes | None = None,
) -> bytes:
    """Build a valid GLB 2.0 binary container from ``gltf_dict`` and optional ``bin_chunk``.

    - Does not mutate ``gltf_dict``.
    - Reuses original JSON chunk bytes when ``gltf_dict`` is an unmodified
      ``GlbJsonDict`` from :func:`parse_glb`, guaranteeing byte-identical
      round-trips.
    - Pads JSON chunk with ASCII spaces (``0x20``) and BIN chunk with NUL bytes
      (``0x00``) to 4-byte boundaries.
    - Validates single embedded-buffer rules and ``buffers[0].byteLength``
      against ``bin_chunk``; never silently adjusts ``byteLength``.
    """
    if not isinstance(gltf_dict, Mapping):
        raise GlbSerializationError(
            f"gltf_dict must be a mapping (dict), got {type(gltf_dict).__name__}."
        )

    bin_bytes: bytes | None
    if bin_chunk is None:
        bin_bytes = None
    elif isinstance(bin_chunk, (bytes, bytearray, memoryview)):
        bin_bytes = bytes(bin_chunk)
    else:
        raise GlbBufferError(
            f"bin_chunk must be bytes or None, got {type(bin_chunk).__name__}."
        )

    _validate_single_embedded_buffer(
        gltf_dict,
        bin_bytes,
        require_aligned_bin=False,
    )

    if (
        isinstance(gltf_dict, GlbJsonDict)
        and gltf_dict._glb_raw_json_bytes is not None
        and _matches_frozen(gltf_dict, gltf_dict._glb_frozen_snapshot)
    ):
        padded_json = _pad_to_4(gltf_dict._glb_raw_json_bytes, JSON_PADDING_BYTE)
    else:
        try:
            json_text = json.dumps(
                gltf_dict,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            )
        except (TypeError, ValueError) as exc:
            raise GlbSerializationError(
                f"Failed to serialize gltf_dict to JSON: {exc}"
            ) from exc
        padded_json = _pad_to_4(json_text.encode("utf-8"), JSON_PADDING_BYTE)

    if len(padded_json) > MAX_UINT32:
        raise GlbSerializationError(
            f"JSON chunk length {len(padded_json)} exceeds GLB uint32 maximum ({MAX_UINT32})."
        )

    padded_bin: bytes | None = None
    if bin_bytes is not None:
        padded_bin = _pad_to_4(bin_bytes, BIN_PADDING_BYTE)
        if len(padded_bin) > MAX_UINT32:
            raise GlbSerializationError(
                f"BIN chunk length {len(padded_bin)} exceeds GLB uint32 maximum ({MAX_UINT32})."
            )

    total_length = GLB_HEADER_SIZE + GLB_CHUNK_HEADER_SIZE + len(padded_json)
    if padded_bin is not None:
        total_length += GLB_CHUNK_HEADER_SIZE + len(padded_bin)

    if total_length > MAX_UINT32:
        raise GlbSerializationError(
            f"Total GLB length {total_length} exceeds GLB uint32 maximum ({MAX_UINT32})."
        )

    parts: list[bytes] = [
        struct.pack("<III", GLB_MAGIC_UINT32, GLB_VERSION, total_length),
        struct.pack("<II", len(padded_json), CHUNK_TYPE_JSON),
        padded_json,
    ]
    if padded_bin is not None:
        parts.append(struct.pack("<II", len(padded_bin), CHUNK_TYPE_BIN))
        parts.append(padded_bin)

    return b"".join(parts)


def convert_glb_bytes(
    data: bytes,
    transform: Callable[[dict[str, Any]], Mapping[str, Any]],
) -> bytes:
    """Apply a dict-level glTF transform to a GLB byte stream, keeping BIN opaque.

    ``transform`` receives ONLY the parsed glTF JSON dict and must return the
    transformed glTF JSON dict. The BIN chunk is held opaquely by this bridge
    and reattached byte-for-byte without modification.
    """
    if not callable(transform):
        raise GlbError(
            f"transform must be callable, got {type(transform).__name__}."
        )
    parsed = parse_glb_detailed(data)
    transformed = transform(parsed.gltf)
    if not isinstance(transformed, Mapping):
        raise GlbError(
            "Dict-level transform must return a glTF JSON dict (Mapping), "
            f"got {type(transformed).__name__}."
        )
    return build_glb(transformed, parsed.bin_chunk)


def convert_glb_with_report(
    data: bytes,
    transform: Callable[[dict[str, Any]], tuple[Mapping[str, Any], Mapping[str, Any]]],
) -> tuple[bytes, dict[str, Any]]:
    """Apply a dict-level Himorogi stage returning ``(gltf_dict, report)`` to GLB bytes.

    The BIN chunk is held opaquely and reattached untouched. If the input GLB
    contained unknown chunks (which are not preserved on output), they are
    recorded under ``report["glb_unknown_chunks"]`` on a shallow copy of the
    returned report dict.
    """
    if not callable(transform):
        raise GlbError(
            f"transform must be callable, got {type(transform).__name__}."
        )
    parsed = parse_glb_detailed(data)
    result = transform(parsed.gltf)
    if not isinstance(result, tuple) or len(result) != 2:
        raise GlbError(
            "Stage transform must return a (converted_gltf, report) 2-tuple."
        )
    transformed_gltf, raw_report = result
    if not isinstance(transformed_gltf, Mapping):
        raise GlbError(
            "Stage transform must return a glTF JSON dict as its first element, "
            f"got {type(transformed_gltf).__name__}."
        )
    if not isinstance(raw_report, Mapping):
        raise GlbError(
            "Stage transform must return a report dict as its second element, "
            f"got {type(raw_report).__name__}."
        )

    out_bytes = build_glb(transformed_gltf, parsed.bin_chunk)
    report = dict(raw_report)
    if parsed.unknown_chunks:
        report["glb_unknown_chunks"] = [dict(chunk) for chunk in parsed.unknown_chunks]
    return out_bytes, report


# ---------------------------------------------------------------------------
# File I/O helpers
# ---------------------------------------------------------------------------


def format_unknown_chunks_note(unknown_chunks: Sequence[Mapping[str, Any]]) -> str:
    """Format a human-readable summary of dropped unknown GLB chunks."""
    if not unknown_chunks:
        return ""
    lines = [
        f"GLB unknown chunks (not preserved in output): {len(unknown_chunks)}"
    ]
    for item in unknown_chunks:
        lines.append(
            f"  - chunk[{item['chunk_index']}]: "
            f"type={item['chunk_type_hex']} ({item['chunk_type_ascii']!r}), "
            f"byte_length={item['byte_length']}"
        )
    return "\n".join(lines) + "\n"


def read_glb_file(path: str | Path) -> GlbParseResult:
    """Read and parse a ``.vrm`` / ``.glb`` file from disk."""
    file_path = Path(path)
    if not file_path.exists():
        raise GlbError(f"Input GLB file not found: '{file_path}'.")
    if not file_path.is_file():
        raise GlbError(f"Input GLB path is not a regular file: '{file_path}'.")
    try:
        raw = file_path.read_bytes()
    except OSError as exc:
        raise GlbError(f"Failed to read GLB file '{file_path}': {exc}") from exc
    return parse_glb_detailed(raw)


def write_glb_file(
    path: str | Path,
    gltf_dict: Mapping[str, Any],
    bin_chunk: bytes | None = None,
) -> bytes:
    """Validate, build in memory, and write a GLB 2.0 file to disk.

    Because ``build_glb`` runs completely in memory before touching disk, no
    output file is created if validation or serialization fails.
    """
    file_path = Path(path)
    if file_path.exists() and file_path.is_dir():
        raise GlbError(f"Output GLB path '{file_path}' points to an existing directory.")
    glb_bytes = build_glb(gltf_dict, bin_chunk)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_bytes(glb_bytes)
    return glb_bytes