"""Batch dry-run conversion CLI for vrm-convert (phase 3).

Converts all glTF JSON files in an input directory using the phase 1 rule
engine (``convert_rules.py``) and phase 2 dry-run applier
(``convert_apply.py``) without modifying their public APIs or overwriting any
input files.

Key guarantees:
- Per-file failures (unreadable files, invalid UTF-8/JSON, glTF schema or type
  errors, serialization errors) do not abort the batch; each failure reason is
  recorded in the aggregate report while remaining files continue processing.
- Output destination collisions (same directory as input, recursive output
  inside input, outputs placed directly inside input directory, overwriting
  input files, intra-batch output collisions such as ``model.gltf`` and
  ``model.json`` mapping to the same target, aggregate report collisions, or
  pre-existing files unless ``overwrite=True``) are rejected during preflight
  before any files or directories are created.
- Uses the Python standard library only and performs no network access.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from convert_apply import InputValidationError, apply_rules_to_gltf
from convert_rules import RuleLoadError, load_rules, resolve_rules_path

BATCH_REPORT_SCHEMA_VERSION = 1
DEFAULT_EXTENSIONS: tuple[str, ...] = (".gltf", ".json")
DEFAULT_REPORT_FILENAME = "batch_report.json"

EXIT_OK = 0
EXIT_PARTIAL_FAILURE = 1
EXIT_FATAL_ERROR = 2


class BatchValidationError(InputValidationError):
    """Raised when batch-level configuration or input directory is invalid."""


class OutputCollisionError(BatchValidationError):
    """Raised when planned output destinations collide or would overwrite files."""


@dataclass(frozen=True)
class PlannedFileConversion:
    """Resolved input and output paths for one file in a batch dry-run."""

    input_path: Path
    relative_path: Path
    output_path: Path
    diff_report_path: Path


def _norm_key(path: Path) -> str:
    """Return a resolved, OS-case-normalized string key for path comparison."""
    return os.path.normcase(str(path.resolve()))


def _is_subpath(candidate: Path, parent: Path) -> bool:
    """Return True if ``candidate`` resolves to ``parent`` or inside it."""
    cand_norm = Path(_norm_key(candidate))
    parent_norm = Path(_norm_key(parent))
    try:
        cand_norm.relative_to(parent_norm)
        return True
    except ValueError:
        return False


def _normalize_extensions(extensions: Sequence[str]) -> tuple[str, ...]:
    """Validate and normalize file extensions (lowercase, leading dot)."""
    if isinstance(extensions, (str, bytes)) or not extensions:
        raise BatchValidationError(
            "At least one file extension must be provided."
        )

    normalized: list[str] = []
    seen: set[str] = set()
    for raw in extensions:
        if not isinstance(raw, str):
            raise BatchValidationError(
                f"Extension must be a string, got {type(raw).__name__}."
            )
        ext = raw.strip().lower()
        if not ext:
            raise BatchValidationError("Extension must not be empty.")
        if not ext.startswith("."):
            ext = f".{ext}"
        if ext == "." or "/" in ext or "\\" in ext:
            raise BatchValidationError(
                f"Invalid file extension '{raw}'."
            )
        if ext not in seen:
            seen.add(ext)
            normalized.append(ext)

    return tuple(normalized)


def _validate_indent(indent: Any) -> int | None:
    """Validate JSON indentation parameter."""
    if indent is None:
        return None
    if isinstance(indent, bool) or not isinstance(indent, int) or indent < 0:
        raise BatchValidationError(
            f"indent must be a non-negative integer or None, got {indent!r}."
        )
    return indent


def default_output_dir(input_dir: str | Path) -> Path:
    """Derive a default output directory outside ``input_dir``."""
    resolved = Path(input_dir).resolve()
    if not resolved.name:
        raise BatchValidationError(
            f"Cannot derive a default output directory for root path '{input_dir}'; "
            "specify --output-dir explicitly."
        )
    return resolved.parent / f"{resolved.name}_converted"


def discover_gltf_files(
    input_dir: str | Path,
    *,
    recursive: bool = False,
    extensions: Sequence[str] = DEFAULT_EXTENSIONS,
) -> list[Path]:
    """Discover glTF JSON files in ``input_dir`` in deterministic sorted order.

    Raises ``BatchValidationError`` if ``input_dir`` does not exist, is not a
    directory, or ``extensions`` is invalid.
    """
    in_dir = Path(input_dir)
    if not in_dir.exists():
        raise BatchValidationError(
            f"Input directory does not exist: '{in_dir}'."
        )
    if not in_dir.is_dir():
        raise BatchValidationError(
            f"Input path is not a directory: '{in_dir}'."
        )

    norm_exts = set(_normalize_extensions(extensions))
    candidates = in_dir.rglob("*") if recursive else in_dir.iterdir()

    matched: list[Path] = []
    for entry in candidates:
        if entry.is_file() and entry.suffix.lower() in norm_exts:
            matched.append(entry)

    matched.sort(
        key=lambda p: (
            p.relative_to(in_dir).as_posix().lower(),
            p.relative_to(in_dir).as_posix(),
        )
    )
    return matched


def _check_ancestors_not_files(target: Path) -> None:
    """Ensure no existing ancestor directory component is actually a file."""
    current = target.resolve().parent
    while True:
        if current.exists() and not current.is_dir():
            raise OutputCollisionError(
                f"Output destination collision: parent path '{current}' "
                f"required for '{target}' already exists as a file."
            )
        if current == current.parent:
            break
        current = current.parent


def plan_batch_outputs(
    input_dir: str | Path,
    output_dir: str | Path,
    input_files: Sequence[Path],
    report_path: str | Path,
    *,
    recursive: bool = False,
    overwrite: bool = False,
) -> list[PlannedFileConversion]:
    """Plan per-file output paths and reject all destination collisions.

    Always rejects:
    - ``output_dir`` resolving to ``input_dir`` (never write outputs alongside
      inputs in the same root directory).
    - ``output_dir`` or any output file inside ``input_dir`` when
      ``recursive=True``.
    - Any output file placed directly inside ``input_dir``.
    - ``output_dir`` or any required output parent directory existing as a file.
    - Any planned output path (converted JSON, per-file diff report, or
      aggregate report) colliding with a discovered input file (even when
      ``overwrite=True``).
    - Any two planned output paths colliding with each other (for example,
      ``avatar.gltf`` and ``avatar.json`` in the same folder both mapping to
      ``avatar.converted.json``, or ``report_path`` colliding with a per-file
      output).
    - Any planned output path pointing to an existing directory.

    Additionally rejects when ``overwrite=False`` (default):
    - Any planned output path or aggregate report path that already exists on
      disk.
    """
    in_dir = Path(input_dir)
    out_dir = Path(output_dir)
    rep_path = Path(report_path)

    in_dir_key = _norm_key(in_dir)
    out_dir_key = _norm_key(out_dir)

    if out_dir_key == in_dir_key:
        raise OutputCollisionError(
            f"Output destination collision: output directory '{out_dir}' "
            f"must not be the same as input directory '{in_dir}'."
        )

    if recursive and _is_subpath(out_dir, in_dir):
        raise OutputCollisionError(
            f"Output destination collision: in recursive mode, output directory "
            f"'{out_dir}' must not be inside input directory '{in_dir}'."
        )

    if out_dir.exists() and not out_dir.is_dir():
        raise OutputCollisionError(
            f"Output destination collision: output directory path '{out_dir}' "
            f"already exists as a file."
        )

    input_file_map: dict[str, Path] = {
        _norm_key(in_file): in_file for in_file in input_files
    }

    planned_targets: dict[str, str] = {}

    def _register_target(target: Path, role: str) -> None:
        resolved_target = target.resolve()
        key = _norm_key(resolved_target)

        if key == in_dir_key:
            raise OutputCollisionError(
                f"Output destination collision: {role} '{target}' "
                f"collides with input directory '{in_dir}'."
            )

        if key in input_file_map:
            raise OutputCollisionError(
                f"Output destination collision: {role} '{target}' "
                f"would overwrite input file '{input_file_map[key]}'."
            )

        if _norm_key(resolved_target.parent) == in_dir_key:
            raise OutputCollisionError(
                f"Output destination collision: {role} '{target}' "
                f"must not be placed directly inside input directory '{in_dir}'."
            )

        if recursive and _is_subpath(resolved_target, in_dir):
            raise OutputCollisionError(
                f"Output destination collision: in recursive mode, {role} '{target}' "
                f"must not be inside input directory '{in_dir}'."
            )

        _check_ancestors_not_files(resolved_target)

        if resolved_target.exists() and resolved_target.is_dir():
            raise OutputCollisionError(
                f"Output destination collision: {role} '{target}' "
                f"already exists as a directory."
            )

        if key in planned_targets:
            other_role = planned_targets[key]
            raise OutputCollisionError(
                f"Output destination collision: {role} and {other_role} "
                f"both resolve to '{target}'."
            )

        if not overwrite and resolved_target.exists():
            raise OutputCollisionError(
                f"Output destination collision: {role} '{target}' "
                f"already exists (pass --overwrite to allow replacing existing outputs)."
            )
        planned_targets[key] = role

    _register_target(rep_path, "aggregate report")

    plans: list[PlannedFileConversion] = []
    for in_file in input_files:
        rel_path = in_file.relative_to(in_dir)
        rel_posix = rel_path.as_posix()
        out_file = out_dir / rel_path.parent / f"{rel_path.stem}.converted.json"
        diff_file = out_dir / rel_path.parent / f"{rel_path.stem}.diff.json"

        _register_target(out_file, f"converted output for '{rel_posix}'")
        _register_target(diff_file, f"diff report for '{rel_posix}'")

        plans.append(
            PlannedFileConversion(
                input_path=in_file,
                relative_path=rel_path,
                output_path=out_file,
                diff_report_path=diff_file,
            )
        )

    return plans


def _serialize_json(data: Any, *, indent: int | None) -> str:
    return (
        json.dumps(
            data,
            indent=indent,
            ensure_ascii=False,
            allow_nan=False,
        )
        + "\n"
    )


def batch_dry_run_convert(
    input_dir: str | Path,
    output_dir: str | Path | None = None,
    *,
    report_path: str | Path | None = None,
    rules_path: str | Path | None = None,
    recursive: bool = False,
    extensions: Sequence[str] = DEFAULT_EXTENSIONS,
    overwrite: bool = False,
    indent: int | None = 2,
) -> dict[str, Any]:
    """Run batch dry-run conversion over all glTF JSON files in ``input_dir``.

    Per-file errors are captured in the returned aggregate report without
    halting the batch. Batch-level validation errors, output destination
    collisions, or invalid rule tables raise ``BatchValidationError``,
    ``OutputCollisionError``, or ``RuleLoadError`` before writing any files.
    """
    validated_indent = _validate_indent(indent)
    norm_exts = _normalize_extensions(extensions)

    in_dir = Path(input_dir)
    input_files = discover_gltf_files(
        in_dir,
        recursive=recursive,
        extensions=norm_exts,
    )

    out_dir = (
        Path(output_dir) if output_dir is not None else default_output_dir(in_dir)
    )
    rep_path = (
        Path(report_path)
        if report_path is not None
        else out_dir / DEFAULT_REPORT_FILENAME
    )

    plans = plan_batch_outputs(
        in_dir,
        out_dir,
        input_files,
        rep_path,
        recursive=recursive,
        overwrite=overwrite,
    )

    resolved_rules_path = (
        Path(rules_path)
        if rules_path is not None
        else resolve_rules_path("lilToon", "MToon")
    )
    rules = load_rules(resolved_rules_path)

    file_results: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    succeeded_files = 0
    failed_files = 0
    total_materials = 0
    converted_materials = 0
    skipped_materials = 0
    total_changes = 0
    total_dropped = 0
    total_unmapped = 0

    for plan in plans:
        rel_posix = plan.relative_path.as_posix()
        wrote_output = False
        try:
            try:
                raw_text = plan.input_path.read_text(encoding="utf-8-sig")
            except OSError as exc:
                raise InputValidationError(
                    f"Failed to read input glTF JSON '{plan.input_path}': {exc}"
                ) from exc
            except UnicodeDecodeError as exc:
                raise InputValidationError(
                    f"Failed to decode input glTF JSON '{plan.input_path}' as UTF-8: {exc}"
                ) from exc

            try:
                gltf_data = json.loads(raw_text)
            except json.JSONDecodeError as exc:
                raise InputValidationError(
                    f"Invalid JSON in input file '{plan.input_path}' "
                    f"(line {exc.lineno}, col {exc.colno}): {exc.msg}"
                ) from exc

            converted_gltf, diff_report = apply_rules_to_gltf(gltf_data, rules)

            try:
                converted_text = _serialize_json(
                    converted_gltf, indent=validated_indent
                )
                diff_text = _serialize_json(
                    diff_report, indent=validated_indent
                )
            except (TypeError, ValueError) as exc:
                raise InputValidationError(
                    f"Failed to serialize conversion output for '{plan.input_path}': {exc}"
                ) from exc

            plan.output_path.parent.mkdir(parents=True, exist_ok=True)
            plan.diff_report_path.parent.mkdir(parents=True, exist_ok=True)
            plan.output_path.write_text(converted_text, encoding="utf-8")
            wrote_output = True
            plan.diff_report_path.write_text(diff_text, encoding="utf-8")

        except (InputValidationError, OSError, TypeError, ValueError) as exc:
            if wrote_output:
                try:
                    plan.output_path.unlink()
                except OSError:
                    pass
            failed_files += 1
            error_type = type(exc).__name__
            error_msg = str(exc)
            file_results.append(
                {
                    "relative_path": rel_posix,
                    "input_path": str(plan.input_path.resolve()),
                    "status": "failed",
                    "output_path": None,
                    "diff_report_path": None,
                    "summary": None,
                    "error_type": error_type,
                    "error": error_msg,
                }
            )
            errors.append(
                {
                    "relative_path": rel_posix,
                    "input_path": str(plan.input_path.resolve()),
                    "error_type": error_type,
                    "error": error_msg,
                }
            )
            continue

        file_summary = diff_report["summary"]
        succeeded_files += 1
        total_materials += file_summary["total_materials"]
        converted_materials += file_summary["converted_materials"]
        skipped_materials += file_summary["skipped_materials"]
        total_changes += file_summary["total_changes"]
        total_dropped += file_summary["total_dropped"]
        total_unmapped += file_summary["total_unmapped"]

        file_results.append(
            {
                "relative_path": rel_posix,
                "input_path": str(plan.input_path.resolve()),
                "status": "succeeded",
                "output_path": str(plan.output_path.resolve()),
                "diff_report_path": str(plan.diff_report_path.resolve()),
                "summary": dict(file_summary),
                "error_type": None,
                "error": None,
            }
        )

    aggregate_report: dict[str, Any] = {
        "schema_version": BATCH_REPORT_SCHEMA_VERSION,
        "input_dir": str(in_dir.resolve()),
        "output_dir": str(out_dir.resolve()),
        "rules_path": str(resolved_rules_path.resolve()),
        "source_shader": rules.source_shader,
        "target_shader": rules.target_shader,
        "target_spec": rules.target_spec,
        "recursive": bool(recursive),
        "extensions": list(norm_exts),
        "summary": {
            "total_files": len(plans),
            "succeeded_files": succeeded_files,
            "failed_files": failed_files,
            "total_materials": total_materials,
            "converted_materials": converted_materials,
            "skipped_materials": skipped_materials,
            "total_changes": total_changes,
            "total_dropped": total_dropped,
            "total_unmapped": total_unmapped,
            "error_count": len(errors),
        },
        "files": file_results,
        "errors": errors,
    }

    report_text = _serialize_json(aggregate_report, indent=validated_indent)
    rep_path.parent.mkdir(parents=True, exist_ok=True)
    rep_path.write_text(report_text, encoding="utf-8")

    return aggregate_report


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="convert_batch.py",
        description=(
            "Batch dry-run conversion of glTF JSON files in a directory using "
            "a vrm-convert rule table. Writes per-file converted glTF JSONs, "
            "per-file diff reports, and an aggregate batch report without "
            "overwriting input files."
        ),
    )
    parser.add_argument(
        "input_dir",
        help="Path to the input directory containing glTF JSON files.",
    )
    parser.add_argument(
        "-o",
        "--output-dir",
        default=None,
        help=(
            "Directory for converted glTF JSON files and per-file diff reports "
            "(default: <input_dir_parent>/<input_dir_name>_converted)."
        ),
    )
    parser.add_argument(
        "--report",
        default=None,
        help=(
            "Output path for the aggregate batch report JSON "
            f"(default: <output_dir>/{DEFAULT_REPORT_FILENAME})."
        ),
    )
    parser.add_argument(
        "-r",
        "--rules",
        default=None,
        help=(
            "Path to the conversion rule table JSON "
            "(default: rules/liltoon_to_mtoon.json)."
        ),
    )
    parser.add_argument(
        "--recursive",
        action="store_true",
        help=(
            "Recursively scan subdirectories of input_dir and mirror their "
            "relative directory layout inside output_dir."
        ),
    )
    parser.add_argument(
        "--extensions",
        nargs="+",
        default=list(DEFAULT_EXTENSIONS),
        help=(
            "File extensions to treat as glTF JSON inputs "
            "(default: .gltf .json)."
        ),
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help=(
            "Allow replacing pre-existing files at output destinations "
            "(never allows overwriting input files or intra-batch collisions)."
        ),
    )
    parser.add_argument(
        "--indent",
        type=int,
        default=2,
        help="JSON indentation spaces for output files (default: 2).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point.

    Returns:
    - ``EXIT_OK`` (0) when all discovered files succeed.
    - ``EXIT_PARTIAL_FAILURE`` (1) when the batch completes and writes the
      aggregate report, but one or more files failed.
    - ``EXIT_FATAL_ERROR`` (2) on configuration, validation, rule-load, or
      output collision errors (no outputs written).
    """
    parser = _build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        in_dir = Path(args.input_dir)
        out_dir = (
            Path(args.output_dir)
            if args.output_dir is not None
            else default_output_dir(in_dir)
        )
        rep_path = (
            Path(args.report)
            if args.report is not None
            else out_dir / DEFAULT_REPORT_FILENAME
        )

        aggregate = batch_dry_run_convert(
            input_dir=in_dir,
            output_dir=out_dir,
            report_path=rep_path,
            rules_path=args.rules,
            recursive=args.recursive,
            extensions=args.extensions,
            overwrite=args.overwrite,
            indent=args.indent,
        )
    except (BatchValidationError, InputValidationError, RuleLoadError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return EXIT_FATAL_ERROR

    for entry in aggregate["files"]:
        if entry["status"] == "succeeded":
            fs = entry["summary"]
            print(
                f"[OK]   {entry['relative_path']}: "
                f"{fs['converted_materials']}/{fs['total_materials']} materials converted, "
                f"{fs['skipped_materials']} skipped, "
                f"{fs['total_changes']} changes"
            )
        else:
            print(
                f"[FAIL] {entry['relative_path']}: "
                f"({entry['error_type']}) {entry['error']}"
            )

    summary = aggregate["summary"]
    print(
        f"Batch dry-run complete: "
        f"{summary['succeeded_files']}/{summary['total_files']} files succeeded, "
        f"{summary['failed_files']} failed | "
        f"materials: {summary['converted_materials']}/{summary['total_materials']} converted, "
        f"{summary['skipped_materials']} skipped | "
        f"changes: {summary['total_changes']} "
        f"({summary['total_dropped']} dropped, {summary['total_unmapped']} unmapped) | "
        f"errors: {summary['error_count']}"
    )
    print(f"Output directory: {aggregate['output_dir']}")
    print(f"Batch report:     {rep_path.resolve()}")

    if summary["failed_files"] > 0:
        return EXIT_PARTIAL_FAILURE
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())