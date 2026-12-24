"""Himorogi integrated CLI bundling all glTF-JSON-level vrm-convert stages.

This module provides a single ``argparse``-based entry point exposing every
existing glTF/VRM JSON stage in this repository as a subcommand by delegating
directly to each module's public API without reimplementing conversion logic.

Subcommands
-----------
- ``lint``            : Read-only VRM/glTF quality diagnostics (``vrm_lint``; JSON & GLB/VRM)
- ``verify``          : Read-only post-conversion reference integrity verification (``vrm_output_verify``; JSON & GLB/VRM)
- ``convert``         : Rule-table material conversion dry-run (``convert_apply`` / ``convert_rules``; JSON & GLB/VRM)
- ``batch``           : Batch directory dry-run rule conversion (``convert_batch``; JSON only)
- ``twist``           : Virtual twist bone generation (``convert_twist``; JSON & GLB/VRM)
- ``expressions``     : VRM 1.0 expression preset auto-mapping (``convert_expressions``; JSON & GLB/VRM)
- ``expressions-v0``  : VRM 0.x BlendShapeMaster auto-mapping (``convert_expressions_v0``; JSON & GLB/VRM)
- ``expression-fill`` : Missing VRM 1.0 expression preset synthesis (``convert_expression_fill``; JSON & GLB/VRM)
- ``mtoon``           : Standard PBR to VRM 1.0 MToon conversion (``convert_mtoon``; JSON & GLB/VRM)
- ``annotate``        : Auto-generate firstPerson and body colliders (``convert_annotate``; JSON & GLB/VRM)
- ``springbone``      : Auto-generate VRMC_springBone springs (``convert_springbone``; JSON & GLB/VRM)
- ``skirt-collider``  : Leg-interference-aware skirt collider generation (``convert_skirt_collider``; JSON & GLB/VRM)
- ``version``         : Bidirectional VRM 0.x <-> VRM 1.0 conversion (``convert_version``; JSON & GLB/VRM)
- ``pmx``             : Experimental PMX -> VRM 1.0 conversion with a mandatory terms check (``convert_pmx``)

Exit Code Convention
--------------------
- ``0`` (``EXIT_OK``):
    Command succeeded without errors.
- ``1`` (``EXIT_PARTIAL_OR_LINT_ERROR``):
    Command completed and produced outputs/reports, but reported non-fatal
    operational findings (``lint --fail-on-error`` with error-severity issues,
    ``verify`` with reference integrity issues unless ``--no-fail-on-issue``,
    or ``batch`` with partial per-file failures).
- ``2`` (``EXIT_INPUT_ERROR``):
    CLI argument error, missing/unreadable input, invalid JSON/glTF/config/rules,
    forbidden output path collision (including output identical to input), or
    I/O error. No output files are created on exit code 2.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import convert_annotate
import convert_apply
import convert_batch
import convert_expression_fill
import convert_expressions
import convert_expressions_v0
import convert_mtoon
import convert_rules
import convert_skirt_collider
import convert_springbone
import convert_twist
import convert_version
import glb_io
import himorogi_overrides
import vrm_lint
import vrm_output_verify

EXIT_OK = 0
EXIT_PARTIAL_OR_LINT_ERROR = 1
EXIT_INPUT_ERROR = 2

SUBCOMMANDS: tuple[str, ...] = (
    "lint",
    "verify",
    "convert",
    "batch",
    "twist",
    "expressions",
    "expressions-v0",
    "expression-fill",
    "mtoon",
    "annotate",
    "springbone",
    "skirt-collider",
    "version",
    "pmx",
)


class HimorogiCLIError(ValueError):
    """Raised when Himorogi CLI arguments, paths, or JSON I/O fail validation."""


def _is_valid_indent(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _validate_indent(indent: Any) -> int:
    if not _is_valid_indent(indent):
        raise HimorogiCLIError(
            f"--indent must be a non-negative integer, got {indent!r}."
        )
    return int(indent)


def _norm_path_key(path: Path) -> str:
    try:
        resolved = path.resolve(strict=False)
    except OSError:
        resolved = Path(os.path.abspath(str(path)))
    return os.path.normcase(os.path.abspath(str(resolved)))


def _same_path(a: Path, b: Path) -> bool:
    """Return True if ``a`` and ``b`` refer to the same filesystem location."""
    if _norm_path_key(a) == _norm_path_key(b):
        return True
    try:
        if a.exists() and b.exists():
            return os.path.samefile(a, b)
    except OSError:
        pass
    return False


def _validate_output_paths(
    output_targets: Sequence[tuple[str, Path]],
    protected_inputs: Sequence[tuple[str, Path]],
) -> None:
    """Ensure no output overwrites an input/config file, collides with another output, or is a directory."""
    seen_outputs: list[tuple[str, Path]] = []
    for out_label, out_path in output_targets:
        if out_path.exists() and out_path.is_dir():
            raise HimorogiCLIError(
                f"{out_label} path '{out_path}' points to an existing directory."
            )
        for in_label, in_path in protected_inputs:
            if _same_path(out_path, in_path):
                raise HimorogiCLIError(
                    f"Refusing to overwrite {in_label} '{in_path}': "
                    f"{out_label} path '{out_path}' must be distinct."
                )
        for prev_label, prev_path in seen_outputs:
            if _same_path(out_path, prev_path):
                raise HimorogiCLIError(
                    f"{out_label} path '{out_path}' collides with {prev_label} path '{prev_path}'."
                )
        seen_outputs.append((out_label, out_path))


def _load_json_file(path: Path, *, label: str = "input glTF JSON") -> Any:
    """Read and parse a UTF-8 JSON file, raising HimorogiCLIError on any problem."""
    if not path.exists():
        raise HimorogiCLIError(f"{label} file not found: '{path}'.")
    if not path.is_file():
        raise HimorogiCLIError(f"{label} path is not a regular file: '{path}'.")
    try:
        raw_text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise HimorogiCLIError(f"Failed to read {label} '{path}': {exc}") from exc
    try:
        return json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise HimorogiCLIError(
            f"Invalid JSON in {label} '{path}' "
            f"(line {exc.lineno}, col {exc.colno}): {exc.msg}"
        ) from exc


def _serialize_json(data: Any, *, indent: int, label: str) -> str:
    """Serialize data to strict UTF-8 JSON in memory before touching disk."""
    try:
        return (
            json.dumps(
                data,
                indent=indent,
                ensure_ascii=False,
                allow_nan=False,
            )
            + "\n"
        )
    except (TypeError, ValueError) as exc:
        raise HimorogiCLIError(f"Failed to serialize {label} to JSON: {exc}") from exc


def _write_text_files(files: Sequence[tuple[Path, str]]) -> None:
    """Write prepared UTF-8 text payloads to disk."""
    for target, payload in files:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(payload, encoding="utf-8")


def _write_binary_files(files: Sequence[tuple[Path, bytes]]) -> None:
    """Write prepared binary payloads to disk."""
    for target, payload in files:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)


def _run_single_file_stage(
    *,
    input_path: Path,
    output_path: Path,
    report_path: Path | None,
    text_report_path: Path | None,
    extra_protected_inputs: Sequence[tuple[str, Path]],
    indent: int,
    transform: Callable[[Any], tuple[dict[str, Any], dict[str, Any]]] | None = None,
    transform_with_bin: (
        Callable[[Any, bytes | None], tuple[dict[str, Any], bytes | None, dict[str, Any]]] | None
    ) = None,
    text_formatter: Callable[[Mapping[str, Any]], str] | None = None,
) -> dict[str, Any]:
    """Shared safe file pipeline for single-file glTF JSON / GLB (.vrm/.glb) conversion stages.

    A stage gives ``transform`` when it only edits the glTF JSON, or
    ``transform_with_bin`` when it also edits the GLB BIN chunk.
    """

    def run(gltf: Any, bin_chunk: bytes | None) -> tuple[dict[str, Any], bytes | None, dict[str, Any]]:
        if transform_with_bin is not None:
            return transform_with_bin(gltf, bin_chunk)
        converted, stage_report = transform(gltf)
        return converted, bin_chunk, stage_report

    valid_indent = _validate_indent(indent)

    output_targets: list[tuple[str, Path]] = [("output", output_path)]
    if report_path is not None:
        output_targets.append(("report", report_path))
    if text_report_path is not None:
        output_targets.append(("text report", text_report_path))

    protected_inputs: list[tuple[str, Path]] = [("input file", input_path)]
    protected_inputs.extend(extra_protected_inputs)

    _validate_output_paths(output_targets, protected_inputs)

    if glb_io.is_glb_path(input_path):
        glb_doc = glb_io.read_glb_file(input_path)
        converted_gltf, out_bin, raw_report = run(glb_doc.gltf, glb_doc.bin_chunk)
        output_glb_bytes = glb_io.build_glb(converted_gltf, out_bin)

        report = dict(raw_report)
        if glb_doc.unknown_chunks:
            report["glb_unknown_chunks"] = [
                dict(chunk) for chunk in glb_doc.unknown_chunks
            ]

        text_writes: list[tuple[Path, str]] = []
        if report_path is not None:
            text_writes.append(
                (report_path, _serialize_json(report, indent=valid_indent, label="stage report"))
            )
        if text_report_path is not None and text_formatter is not None:
            text_payload = text_formatter(report)
            if glb_doc.unknown_chunks:
                text_payload = (
                    text_payload
                    + "\n"
                    + glb_io.format_unknown_chunks_note(glb_doc.unknown_chunks)
                )
            text_writes.append((text_report_path, text_payload))

        _write_binary_files([(output_path, output_glb_bytes)])
        if text_writes:
            _write_text_files(text_writes)
        if glb_doc.unknown_chunks:
            sys.stderr.write(glb_io.format_unknown_chunks_note(glb_doc.unknown_chunks))
        return report

    gltf_data = _load_json_file(input_path, label="input glTF JSON")
    converted_gltf, _, report = run(gltf_data, None)

    writes: list[tuple[Path, str]] = [
        (output_path, _serialize_json(converted_gltf, indent=valid_indent, label="converted glTF"))
    ]
    if report_path is not None:
        writes.append(
            (report_path, _serialize_json(report, indent=valid_indent, label="stage report"))
        )
    if text_report_path is not None and text_formatter is not None:
        writes.append((text_report_path, text_formatter(report)))

    _write_text_files(writes)
    return report


def _cmd_lint(args: argparse.Namespace) -> int:
    valid_indent = _validate_indent(args.indent)
    in_path = Path(args.input)
    cfg_path = Path(args.config) if args.config is not None else vrm_lint.DEFAULT_CONFIG_PATH
    json_out = Path(args.json_out) if args.json_out is not None else None
    text_out = Path(args.text_out) if args.text_out is not None else None

    output_targets: list[tuple[str, Path]] = []
    if json_out is not None:
        output_targets.append(("JSON report output", json_out))
    if text_out is not None:
        output_targets.append(("text report output", text_out))

    _validate_output_paths(
        output_targets,
        [("input file", in_path), ("config file", cfg_path)],
    )

    unknown_chunks: tuple[dict[str, Any], ...] = ()
    if glb_io.is_glb_path(in_path):
        glb_doc = glb_io.read_glb_file(in_path)
        gltf_data: Any = glb_doc.gltf
        unknown_chunks = glb_doc.unknown_chunks
    else:
        gltf_data = _load_json_file(in_path, label="input glTF JSON")

    report = vrm_lint.lint_gltf(gltf_data, config_path=args.config)
    if unknown_chunks:
        report = dict(report)
        report["glb_unknown_chunks"] = [dict(chunk) for chunk in unknown_chunks]

    text_report = vrm_lint.format_report_text(report)
    if unknown_chunks:
        text_report = (
            text_report
            + "\n"
            + glb_io.format_unknown_chunks_note(unknown_chunks)
        )
    json_report = vrm_lint.format_report_json(report, indent=valid_indent)

    writes: list[tuple[Path, str]] = []
    if json_out is not None:
        writes.append((json_out, json_report))
    if text_out is not None:
        writes.append((text_out, text_report))
    if writes:
        _write_text_files(writes)

    if args.format == "text":
        sys.stdout.write(text_report)
    elif args.format == "json":
        sys.stdout.write(json_report)
    else:
        sys.stdout.write(text_report)
        sys.stdout.write("\n")
        sys.stdout.write(json_report)

    if args.fail_on_error and report["summary"]["error"] > 0:
        return EXIT_PARTIAL_OR_LINT_ERROR
    return EXIT_OK


def _cmd_verify(args: argparse.Namespace) -> int:
    valid_indent = _validate_indent(args.indent)
    in_path = Path(args.input)
    json_out = Path(args.json_out) if args.json_out is not None else None
    text_out = Path(args.text_out) if args.text_out is not None else None

    output_targets: list[tuple[str, Path]] = []
    if json_out is not None:
        output_targets.append(("JSON report output", json_out))
    if text_out is not None:
        output_targets.append(("text report output", text_out))

    _validate_output_paths(
        output_targets,
        [("input file", in_path)],
    )

    unknown_chunks: tuple[dict[str, Any], ...] = ()
    if glb_io.is_glb_path(in_path):
        glb_doc = glb_io.read_glb_file(in_path)
        gltf_data: Any = glb_doc.gltf
        unknown_chunks = glb_doc.unknown_chunks
    else:
        gltf_data = _load_json_file(in_path, label="input glTF JSON")

    report = vrm_output_verify.verify_gltf(gltf_data)
    if unknown_chunks:
        report = dict(report)
        report["glb_unknown_chunks"] = [dict(chunk) for chunk in unknown_chunks]

    text_report = vrm_output_verify.format_report_text(report)
    if unknown_chunks:
        text_report = (
            text_report
            + "\n"
            + glb_io.format_unknown_chunks_note(unknown_chunks)
        )
    json_report = vrm_output_verify.format_report_json(report, indent=valid_indent)

    writes: list[tuple[Path, str]] = []
    if json_out is not None:
        writes.append((json_out, json_report))
    if text_out is not None:
        writes.append((text_out, text_report))
    if writes:
        _write_text_files(writes)

    if args.format == "text":
        sys.stdout.write(text_report)
    elif args.format == "json":
        sys.stdout.write(json_report)
    else:
        sys.stdout.write(text_report)
        sys.stdout.write("\n")
        sys.stdout.write(json_report)

    if not args.no_fail_on_issue and report["summary"]["issue_checks"] > 0:
        return EXIT_PARTIAL_OR_LINT_ERROR
    return EXIT_OK


def _cmd_convert(args: argparse.Namespace) -> int:
    in_path = Path(args.input)
    out_path = Path(args.output)
    rep_path = Path(args.report) if args.report is not None else None
    rules_path = (
        Path(args.rules)
        if args.rules is not None
        else convert_rules.resolve_rules_path("lilToon", "MToon")
    )

    def _transform(gltf: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        rules = convert_rules.load_rules(rules_path)
        return convert_apply.apply_rules_to_gltf(gltf, rules)

    report = _run_single_file_stage(
        input_path=in_path,
        output_path=out_path,
        report_path=rep_path,
        text_report_path=None,
        extra_protected_inputs=[("rules file", rules_path)],
        indent=args.indent,
        transform=_transform,
    )
    s = report["summary"]
    print(
        f"Rule conversion complete: "
        f"{s['converted_materials']}/{s['total_materials']} materials converted, "
        f"{s['skipped_materials']} skipped, "
        f"{s['total_changes']} changes "
        f"({s['total_dropped']} dropped, {s['total_unmapped']} unmapped). "
        f"Output: {out_path}"
    )
    return EXIT_OK


def _cmd_batch(args: argparse.Namespace) -> int:
    valid_indent = _validate_indent(args.indent)
    in_dir = Path(args.input_dir)
    out_dir = Path(args.output_dir)
    rep_path = (
        Path(args.report)
        if args.report is not None
        else out_dir / convert_batch.DEFAULT_REPORT_FILENAME
    )

    if _same_path(in_dir, out_dir):
        raise HimorogiCLIError(
            f"Refusing to use input directory '{in_dir}' as output directory '{out_dir}'."
        )

    aggregate = convert_batch.batch_dry_run_convert(
        input_dir=in_dir,
        output_dir=out_dir,
        report_path=rep_path,
        rules_path=args.rules,
        recursive=args.recursive,
        extensions=args.extensions,
        overwrite=args.overwrite,
        indent=valid_indent,
    )
    s = aggregate["summary"]
    print(
        f"Batch dry-run complete: "
        f"{s['succeeded_files']}/{s['total_files']} files succeeded, "
        f"{s['failed_files']} failed | "
        f"materials: {s['converted_materials']}/{s['total_materials']} converted, "
        f"{s['skipped_materials']} skipped | "
        f"changes: {s['total_changes']}. "
        f"Output dir: {out_dir}"
    )
    if s["failed_files"] > 0:
        return EXIT_PARTIAL_OR_LINT_ERROR
    return EXIT_OK


def _cmd_twist(args: argparse.Namespace) -> int:
    in_path = Path(args.input)
    out_path = Path(args.output)
    rep_path = Path(args.report) if args.report is not None else None

    def _transform(
        gltf: Any, bin_chunk: bytes | None
    ) -> tuple[dict[str, Any], bytes | None, dict[str, Any]]:
        return convert_twist.generate_twist_bones_with_bin(
            gltf,
            bin_chunk,
            chains=args.chains,
            twist_count=args.twist_count,
            skin_index=args.skin_index,
            emit_constraints=not args.no_constraints,
            interpolation=args.interpolation,
        )

    report = _run_single_file_stage(
        input_path=in_path,
        output_path=out_path,
        report_path=rep_path,
        text_report_path=None,
        extra_protected_inputs=[],
        indent=args.indent,
        transform_with_bin=_transform,
    )
    s = report["summary"]
    print(
        f"Twist bone generation complete: "
        f"{s['chains_processed']} chain(s), {s['bones_added']} twist bone(s) added "
        f"(joints: {s['joint_count_before']} -> {s['joint_count_after']}), "
        f"{s['redistributed_vertices']} vertices redistributed, "
        f"{s['constraints_emitted']} constraint(s). "
        f"Output: {out_path}"
    )
    if "not_applied" in report:
        print(f"Left unchanged: {report['not_applied']['detail']}")
    return EXIT_OK


def _cmd_expressions(args: argparse.Namespace) -> int:
    in_path = Path(args.input)
    out_path = Path(args.output)
    rep_path = Path(args.report) if args.report is not None else None
    dict_path = convert_expressions.resolve_dictionary_path(args.dictionary)

    def _transform(gltf: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        dictionary = convert_expressions.load_expression_dictionary(dict_path)
        return convert_expressions.map_expressions(
            gltf,
            dictionary,
            confidence_threshold=args.threshold,
            proposal_threshold=args.proposal_threshold,
        )

    report = _run_single_file_stage(
        input_path=in_path,
        output_path=out_path,
        report_path=rep_path,
        text_report_path=None,
        extra_protected_inputs=[("dictionary file", dict_path)],
        indent=args.indent,
        transform=_transform,
    )
    s = report["summary"]
    print(
        f"Expression mapping (VRM 1.0) complete: "
        f"{s['newly_assigned_preset_count']} preset(s) newly assigned "
        f"({s['preserved_preset_count']} preserved, {s['missing_preset_count']} missing), "
        f"{s['newly_assigned_morphs']}/{s['total_morphs']} morph(s) bound. "
        f"Output: {out_path}"
    )
    return EXIT_OK


def _cmd_expressions_v0(args: argparse.Namespace) -> int:
    in_path = Path(args.input)
    out_path = Path(args.output)
    rep_path = Path(args.report) if args.report is not None else None
    dict_path = convert_expressions.resolve_dictionary_path(args.dictionary)
    v0_map_path = convert_expressions_v0.resolve_v0_mapping_path(args.v0_mapping)

    def _transform(gltf: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        dictionary = convert_expressions.load_expression_dictionary(dict_path)
        v0_mapping = convert_expressions_v0.load_v0_preset_mapping(v0_map_path)
        return convert_expressions_v0.map_expressions_v0(
            gltf,
            dictionary,
            v0_mapping,
            confidence_threshold=args.threshold,
            proposal_threshold=args.proposal_threshold,
        )

    report = _run_single_file_stage(
        input_path=in_path,
        output_path=out_path,
        report_path=rep_path,
        text_report_path=None,
        extra_protected_inputs=[
            ("dictionary file", dict_path),
            ("VRM 0.x mapping file", v0_map_path),
        ],
        indent=args.indent,
        transform=_transform,
    )
    s = report["summary"]
    print(
        f"Expression mapping (VRM 0.x) complete: "
        f"{s['newly_assigned_preset_count']} preset(s) newly assigned "
        f"({s['preserved_preset_count']} preserved, {s['missing_preset_count']} missing), "
        f"{s['newly_assigned_morphs']}/{s['total_morphs']} morph(s) bound. "
        f"Output: {out_path}"
    )
    return EXIT_OK


def _cmd_expression_fill(args: argparse.Namespace) -> int:
    in_path = Path(args.input)
    out_path = Path(args.output)
    rep_path = Path(args.report) if args.report is not None else None
    rules_path = (
        Path(args.rules)
        if args.rules is not None
        else convert_expression_fill.DEFAULT_RULES_PATH
    )
    map_rep_path = Path(args.mapping_report) if args.mapping_report is not None else None

    protected: list[tuple[str, Path]] = [("synthesis rules file", rules_path)]
    if map_rep_path is not None:
        protected.append(("mapping report file", map_rep_path))

    def _transform(gltf: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        mapping_report = (
            _load_json_file(map_rep_path, label="mapping report JSON")
            if map_rep_path is not None
            else None
        )
        rules = convert_expression_fill.load_synthesis_rules(rules_path)
        return convert_expression_fill.fill_missing_expressions(
            gltf,
            rules=rules,
            mapping_report=mapping_report,
        )

    report = _run_single_file_stage(
        input_path=in_path,
        output_path=out_path,
        report_path=rep_path,
        text_report_path=None,
        extra_protected_inputs=protected,
        indent=args.indent,
        transform=_transform,
    )
    s = report["summary"]
    print(
        f"Expression fill complete: "
        f"{s['filled_preset_count']} preset(s) synthesized "
        f"({s['preserved_preset_count']} preserved, "
        f"{s['remaining_missing_preset_count']} still missing), "
        f"{s['synthesized_bind_count']} bind(s) generated. "
        f"Output: {out_path}"
    )
    return EXIT_OK


def _cmd_mtoon(args: argparse.Namespace) -> int:
    in_path = Path(args.input)
    out_path = Path(args.output)
    rep_path = Path(args.report) if args.report is not None else None
    options = convert_mtoon.MToonConversionOptions(
        shade_darken_factor=args.shade_darken,
        shading_shift_factor=args.shading_shift,
        shading_toony_factor=args.shading_toony,
        gi_equalization_factor=args.gi_equalization,
        outline_width_mode=args.outline_mode,
        outline_width_factor=args.outline_width,
        outline_color_darken_factor=args.outline_darken,
    )

    def _transform(gltf: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        return convert_mtoon.convert_gltf_to_mtoon(gltf, options=options)

    report = _run_single_file_stage(
        input_path=in_path,
        output_path=out_path,
        report_path=rep_path,
        text_report_path=None,
        extra_protected_inputs=[],
        indent=args.indent,
        transform=_transform,
    )
    s = report["summary"]
    print(
        f"MToon conversion complete: "
        f"{s['converted_materials']}/{s['total_materials']} materials converted, "
        f"{s['already_mtoon_materials']} already MToon, "
        f"{s['out_of_scope_materials']} out of scope. "
        f"Output: {out_path}"
    )
    return EXIT_OK

def _cmd_annotate(args: argparse.Namespace) -> int:
    in_path = Path(args.input)
    out_path = Path(args.output)
    rep_path = Path(args.report) if args.report is not None else None
    txt_path = Path(args.text_report) if args.text_report is not None else None
    cfg_path = (
        Path(args.config)
        if args.config is not None
        else convert_annotate.DEFAULT_CONFIG_PATH
    )

    def _transform(gltf: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        return convert_annotate.annotate_gltf(
            gltf,
            config_path=args.config,
            generate_first_person=not args.no_first_person,
            generate_colliders=not args.no_colliders,
        )

    report = _run_single_file_stage(
        input_path=in_path,
        output_path=out_path,
        report_path=rep_path,
        text_report_path=txt_path,
        extra_protected_inputs=[("config file", cfg_path)],
        indent=args.indent,
        transform=_transform,
        text_formatter=convert_annotate.format_annotate_report_text,
    )
    s = report["summary"]
    print(
        f"Auto-annotation complete: "
        f"firstPerson(generated={s['first_person_generated']}, "
        f"existing={s['first_person_existing']}, "
        f"needs_confirmation={s['first_person_needs_confirmation']}), "
        f"colliders(generated={s['colliders_generated']}, "
        f"existing={s['colliders_existing']}, "
        f"skipped={s['colliders_skipped']}). "
        f"Output: {out_path}"
    )
    return EXIT_OK


def _cmd_springbone(args: argparse.Namespace) -> int:
    in_path = Path(args.input)
    out_path = Path(args.output)
    rep_path = Path(args.report) if args.report is not None else None
    txt_path = Path(args.text_report) if args.text_report is not None else None
    presets_path = (
        Path(args.presets)
        if args.presets is not None
        else convert_springbone.DEFAULT_PRESETS_PATH
    )
    overrides_path = Path(args.overrides) if args.overrides is not None else None

    cats: list[str] | None = None
    if args.categories is not None:
        cats = [c.strip() for c in args.categories.split(",") if c.strip()]
        if not cats:
            raise HimorogiCLIError(
                "--categories must specify at least one category name."
            )

    def _transform(gltf: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        return convert_springbone.generate_springbones(
            gltf,
            presets_path=args.presets,
            categories=cats,
            link_existing_collider_groups=False if args.no_link_colliders else None,
            overrides=args.overrides,
        )

    extra_protected: list[tuple[str, Path]] = [("presets file", presets_path)]
    if overrides_path is not None:
        extra_protected.append(("overrides file", overrides_path))

    report = _run_single_file_stage(
        input_path=in_path,
        output_path=out_path,
        report_path=rep_path,
        text_report_path=txt_path,
        extra_protected_inputs=extra_protected,
        indent=args.indent,
        transform=_transform,
        text_formatter=convert_springbone.format_springbone_report_text,
    )
    s = report["summary"]
    print(
        f"SpringBone generation complete: "
        f"generated={s['springs_generated']} (joints={s['joints_generated']}), "
        f"existing={s['springs_existing_before']}, "
        f"excluded_chains={s['excluded_chains_count']}, "
        f"colliders_preserved={s['colliders_preserved']}. "
        f"Output: {out_path}"
    )
    return EXIT_OK


def _cmd_skirt_collider(args: argparse.Namespace) -> int:
    in_path = Path(args.input)
    out_path = Path(args.output)
    rep_path = Path(args.report) if args.report is not None else None
    txt_path = Path(args.text_report) if args.text_report is not None else None
    cfg_path = (
        Path(args.config)
        if args.config is not None
        else convert_skirt_collider.DEFAULT_CONFIG_PATH
    )

    def _transform(gltf: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        return convert_skirt_collider.generate_skirt_colliders(
            gltf,
            config_path=args.config,
        )

    report = _run_single_file_stage(
        input_path=in_path,
        output_path=out_path,
        report_path=rep_path,
        text_report_path=txt_path,
        extra_protected_inputs=[("config file", cfg_path)],
        indent=args.indent,
        transform=_transform,
        text_formatter=convert_skirt_collider.format_skirt_collider_report_text,
    )
    s = report["summary"]
    print(
        f"Skirt collider generation complete: "
        f"chains(confirmed={s['confirmed_skirt_chains']}, "
        f"needs_confirmation={s['needs_confirmation_chains']}, "
        f"excluded={s['excluded_chains']}), "
        f"colliders(generated={s['colliders_generated']}, "
        f"existing={s['colliders_existing']}, "
        f"skipped={s['colliders_skipped']}). "
        f"Output: {out_path}"
    )
    return EXIT_OK


def _cmd_version(args: argparse.Namespace) -> int:
    in_path = Path(args.input)
    out_path = Path(args.output)
    rep_path = Path(args.report) if args.report is not None else None
    txt_path = Path(args.text_report) if args.text_report is not None else None
    map_path = (
        Path(args.mapping)
        if args.mapping is not None
        else convert_version.DEFAULT_MAPPING_PATH
    )

    def _transform(
        gltf: Any, bin_chunk: bytes | None
    ) -> tuple[dict[str, Any], bytes | None, dict[str, Any]]:
        return convert_version.convert_version_with_bin(
            gltf,
            bin_chunk,
            args.target,
            mapping_path=args.mapping,
        )

    report = _run_single_file_stage(
        input_path=in_path,
        output_path=out_path,
        report_path=rep_path,
        text_report_path=txt_path,
        extra_protected_inputs=[("mapping file", map_path)],
        indent=args.indent,
        transform_with_bin=_transform,
        text_formatter=convert_version.format_version_report_text,
    )
    s = report["summary"]
    print(
        f"VRM version conversion complete ({report['source_version']} -> {report['target_version']}): "
        f"converted={s['converted_count']}, "
        f"kept_unconvertible={s['kept_unconvertible_count']}, "
        f"information_loss={s['information_loss_count']}. "
        f"Output: {out_path}"
    )
    return EXIT_OK


def _cmd_pmx(args: argparse.Namespace) -> int:
    import convert_pmx  # loaded here: the published web page ships without it

    in_path, out_path = Path(args.input), Path(args.output)
    rep_path = Path(args.report) if args.report is not None else None
    if not glb_io.is_glb_path(out_path):
        raise HimorogiCLIError("the output of 'pmx' must be a .vrm or .glb file.")
    targets = [("output", out_path)] + ([("report", rep_path)] if rep_path else [])
    bundled = [Path(p) for p in args.bundled or ()]
    _validate_output_paths(
        targets, [("input file", in_path)] + [("bundled file", p) for p in bundled]
    )
    try:
        gltf, bin_chunk, report = convert_pmx.convert_pmx(
            in_path, bundled_files=bundled, author=args.author
        )
    except (convert_pmx.PmxConversionError, convert_pmx.PmxParseError) as exc:
        raise HimorogiCLIError(str(exc)) from exc
    payload = glb_io.build_glb(gltf, bin_chunk)
    report_text = _serialize_json(report, indent=_validate_indent(args.indent), label="report")
    _write_binary_files([(out_path, payload)])
    if rep_path:
        _write_text_files([(rep_path, report_text)])
    print(convert_pmx.format_summary(report) + f"Output: {out_path}")
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    """Build and return the top-level Himorogi integrated CLI parser."""
    parser = argparse.ArgumentParser(
        prog="himorogi",
        description=(
            "Himorogi integrated CLI for vrm-convert (glTF JSON .gltf/.json and GLB/VRM .vrm/.glb). "
            "Bundles all existing vrm-convert stages under a single entry point "
            "without overwriting input files."
        ),
    )
    subparsers = parser.add_subparsers(
        dest="command",
        metavar="SUBCOMMAND",
        required=True,
        title="subcommands",
        description="Available vrm-convert stages (run 'himorogi <SUBCOMMAND> --help' for options):",
    )

    # 1. lint (vrm_lint.py)
    p_lint = subparsers.add_parser(
        "lint",
        help="Inspect glTF JSON or GLB/VRM and run read-only quality diagnostics (vrm_lint).",
        description="Read-only VRM/glTF quality diagnostics (inspect/lint) on glTF JSON or GLB/VRM files.",
    )
    p_lint.add_argument(
        "input",
        help="Input glTF JSON (.gltf/.json) or GLB/VRM (.vrm/.glb) file path.",
    )
    p_lint.add_argument(
        "--config",
        default=None,
        help=f"External lint thresholds JSON path (default: {vrm_lint.DEFAULT_CONFIG_PATH}).",
    )
    p_lint.add_argument(
        "--format",
        choices=("text", "json", "both"),
        default="text",
        help="Output format printed to stdout (default: text).",
    )
    p_lint.add_argument(
        "-o",
        "--output",
        "--json-out",
        "-r",
        "--report",
        dest="json_out",
        default=None,
        help="Optional output file path for the JSON diagnostic report (must differ from input).",
    )
    p_lint.add_argument(
        "--text-out",
        default=None,
        help="Optional output file path for the text diagnostic report (must differ from input).",
    )
    p_lint.add_argument(
        "--indent",
        type=int,
        default=2,
        help="JSON indentation spaces (default: 2).",
    )
    p_lint.add_argument(
        "--fail-on-error",
        action="store_true",
        help="Exit with code 1 if one or more error-severity lint issues are detected.",
    )
    p_lint.set_defaults(handler=_cmd_lint)

    # 1b. verify (vrm_output_verify.py)
    p_verify = subparsers.add_parser(
        "verify",
        help="Verify post-conversion glTF/VRM reference integrity (vrm_output_verify).",
        description=(
            "Read-only post-conversion reference integrity verifier for glTF JSON "
            "(.gltf/.json) or GLB/VRM (.vrm/.glb) files."
        ),
    )
    p_verify.add_argument(
        "input",
        help="Input glTF JSON (.gltf/.json) or GLB/VRM (.vrm/.glb) file path.",
    )
    p_verify.add_argument(
        "--format",
        choices=("text", "json", "both"),
        default="text",
        help="Output format printed to stdout (default: text).",
    )
    p_verify.add_argument(
        "-o",
        "--output",
        "--json-out",
        "-r",
        "--report",
        dest="json_out",
        default=None,
        help="Optional output file path for the JSON verification report (must differ from input).",
    )
    p_verify.add_argument(
        "--text-out",
        "--text-report",
        dest="text_out",
        default=None,
        help="Optional output file path for the text verification report (must differ from input).",
    )
    p_verify.add_argument(
        "--indent",
        type=int,
        default=2,
        help="JSON indentation spaces (default: 2).",
    )
    p_verify.add_argument(
        "--no-fail-on-issue",
        action="store_true",
        help=(
            "Exit with code 0 even when reference integrity issues are detected "
            "(default exits with code 1 when issues exist)."
        ),
    )
    p_verify.set_defaults(handler=_cmd_verify)

    # 2. convert (convert_apply.py + convert_rules.py)
    p_convert = subparsers.add_parser(
        "convert",
        help="Apply material conversion rules dry-run to a glTF JSON or GLB/VRM file (convert_apply).",
        description=(
            "Dry-run conversion of glTF JSON or GLB/VRM materials using a vrm-convert rule table "
            "(default: lilToon -> MToon) without modifying the input file."
        ),
    )
    p_convert.add_argument(
        "input",
        help="Input glTF JSON (.gltf/.json) or GLB/VRM (.vrm/.glb) file path.",
    )
    p_convert.add_argument(
        "-o",
        "--output",
        required=True,
        help="Required output path for converted glTF JSON or GLB/VRM (matches input format; must differ from input).",
    )
    p_convert.add_argument(
        "-r",
        "--report",
        default=None,
        help="Optional output path for the conversion diff report JSON.",
    )
    p_convert.add_argument(
        "--rules",
        default=None,
        help="Conversion rule table JSON path (default: rules/liltoon_to_mtoon.json).",
    )
    p_convert.add_argument(
        "--indent",
        type=int,
        default=2,
        help="JSON indentation spaces (default: 2).",
    )
    p_convert.set_defaults(handler=_cmd_convert)

    # 3. batch (convert_batch.py)
    p_batch = subparsers.add_parser(
        "batch",
        help="Batch dry-run material rule conversion over a directory of glTF JSON files (convert_batch; JSON only).",
        description=(
            "Batch dry-run conversion of all glTF JSON (.gltf/.json) files in an input directory "
            "into a separate output directory without overwriting inputs (GLB/VRM binary files are not supported)."
        ),
    )
    p_batch.add_argument(
        "input_dir",
        help="Input directory containing glTF JSON (.gltf/.json) files (GLB/VRM .vrm/.glb files are NOT supported).",
    )
    p_batch.add_argument(
        "-o",
        "--output-dir",
        required=True,
        help="Required output directory for converted files (must differ from input_dir).",
    )
    p_batch.add_argument(
        "-r",
        "--report",
        default=None,
        help=f"Aggregate batch report JSON path (default: <output_dir>/{convert_batch.DEFAULT_REPORT_FILENAME}).",
    )
    p_batch.add_argument(
        "--rules",
        default=None,
        help="Conversion rule table JSON path (default: rules/liltoon_to_mtoon.json).",
    )
    p_batch.add_argument(
        "--recursive",
        action="store_true",
        help="Recursively scan subdirectories of input_dir.",
    )
    p_batch.add_argument(
        "--extensions",
        nargs="+",
        default=list(convert_batch.DEFAULT_EXTENSIONS),
        help="File extensions to treat as glTF JSON inputs (default: .gltf .json).",
    )
    p_batch.add_argument(
        "--overwrite",
        action="store_true",
        help="Allow replacing pre-existing files at output destinations (never overwrites inputs).",
    )
    p_batch.add_argument(
        "--indent",
        type=int,
        default=2,
        help="JSON indentation spaces (default: 2).",
    )
    p_batch.set_defaults(handler=_cmd_batch)

    # 4. twist (convert_twist.py)
    p_twist = subparsers.add_parser(
        "twist",
        help="Generate virtual twist bones on target limb chains (convert_twist).",
        description=(
            "Synthesize virtual twist bones on target limb chains in a glTF JSON (.gltf/.json) "
            "or GLB/VRM (.vrm/.glb) file."
        ),
    )
    p_twist.add_argument(
        "input",
        help=(
            "Input glTF JSON (.gltf/.json) or GLB/VRM (.vrm/.glb) file path "
            "(vertex weights are moved to the new bones; compressed meshes are left unchanged)."
        ),
    )
    p_twist.add_argument(
        "-o",
        "--output",
        required=True,
        help="Required output path for converted glTF JSON or GLB/VRM (matches input format; must differ from input).",
    )
    p_twist.add_argument(
        "-r",
        "--report",
        default=None,
        help="Optional output path for the twist diff report JSON.",
    )
    p_twist.add_argument(
        "--chains",
        nargs="+",
        default=list(convert_twist.DEFAULT_CHAINS),
        help=(
            "Target chain names or groups (default: forearm). "
            "Supported: forearm, left_forearm, right_forearm, shin, left_shin, right_shin."
        ),
    )
    p_twist.add_argument(
        "--twist-count",
        type=int,
        default=convert_twist.DEFAULT_TWIST_COUNT,
        help=(
            f"Number of twist bones per chain "
            f"({convert_twist.MIN_TWIST_COUNT}-{convert_twist.MAX_TWIST_COUNT}, "
            f"default: {convert_twist.DEFAULT_TWIST_COUNT})."
        ),
    )
    p_twist.add_argument(
        "--skin-index",
        type=int,
        default=None,
        help="Index of the glTF skin to convert (default: every skin that has the chain).",
    )
    p_twist.add_argument(
        "--interpolation",
        choices=sorted(convert_twist.SUPPORTED_INTERPOLATIONS),
        default=convert_twist.DEFAULT_INTERPOLATION,
        help=f"Axial weight redistribution curve (default: {convert_twist.DEFAULT_INTERPOLATION}).",
    )
    p_twist.add_argument(
        "--no-constraints",
        action="store_true",
        help="Do not emit VRMC_node_constraint Roll nodes.",
    )
    p_twist.add_argument(
        "--indent",
        type=int,
        default=2,
        help="JSON indentation spaces (default: 2).",
    )
    p_twist.set_defaults(handler=_cmd_twist)

    # 5. expressions (convert_expressions.py)
    p_expr = subparsers.add_parser(
        "expressions",
        help="Auto-map morph targets to VRM 1.0 expression presets (convert_expressions).",
        description="Map glTF morph target names to VRM 1.0 expression presets using an external dictionary.",
    )
    p_expr.add_argument(
        "input",
        help="Input glTF JSON (.gltf/.json) or GLB/VRM (.vrm/.glb) file path.",
    )
    p_expr.add_argument(
        "-o",
        "--output",
        required=True,
        help="Required output path for converted glTF JSON or GLB/VRM (matches input format; must differ from input).",
    )
    p_expr.add_argument(
        "-r",
        "--report",
        default=None,
        help="Optional output path for the expression mapping report JSON.",
    )
    p_expr.add_argument(
        "-d",
        "--dictionary",
        default=None,
        help=f"Expression preset dictionary JSON path (default: {convert_expressions.DEFAULT_DICTIONARY_PATH}).",
    )
    p_expr.add_argument(
        "--threshold",
        type=float,
        default=convert_expressions.DEFAULT_AUTO_APPLY_THRESHOLD,
        help=f"Auto-apply confidence threshold (default: {convert_expressions.DEFAULT_AUTO_APPLY_THRESHOLD}).",
    )
    p_expr.add_argument(
        "--proposal-threshold",
        type=float,
        default=convert_expressions.DEFAULT_PROPOSAL_THRESHOLD,
        help=f"Proposal confidence threshold (default: {convert_expressions.DEFAULT_PROPOSAL_THRESHOLD}).",
    )
    p_expr.add_argument(
        "--indent",
        type=int,
        default=2,
        help="JSON indentation spaces (default: 2).",
    )
    p_expr.set_defaults(handler=_cmd_expressions)

    # 6. expressions-v0 (convert_expressions_v0.py)
    p_expr0 = subparsers.add_parser(
        "expressions-v0",
        help="Auto-map morph targets to VRM 0.x BlendShapeMaster presets (convert_expressions_v0).",
        description="Map glTF morph target names to VRM 0.x BlendShapeMaster presets.",
    )
    p_expr0.add_argument(
        "input",
        help="Input glTF JSON (.gltf/.json) or GLB/VRM (.vrm/.glb) file path.",
    )
    p_expr0.add_argument(
        "-o",
        "--output",
        required=True,
        help="Required output path for converted glTF JSON or GLB/VRM (matches input format; must differ from input).",
    )
    p_expr0.add_argument(
        "-r",
        "--report",
        default=None,
        help="Optional output path for the VRM 0.x mapping report JSON.",
    )
    p_expr0.add_argument(
        "-d",
        "--dictionary",
        default=None,
        help=f"VRM 1.0 expression dictionary JSON path (default: {convert_expressions.DEFAULT_DICTIONARY_PATH}).",
    )
    p_expr0.add_argument(
        "-m",
        "--v0-mapping",
        default=None,
        help=f"VRM 1.0 -> VRM 0.x preset mapping JSON path (default: {convert_expressions_v0.DEFAULT_V0_MAPPING_PATH}).",
    )
    p_expr0.add_argument(
        "--threshold",
        type=float,
        default=convert_expressions.DEFAULT_AUTO_APPLY_THRESHOLD,
        help=f"Auto-apply confidence threshold (default: {convert_expressions.DEFAULT_AUTO_APPLY_THRESHOLD}).",
    )
    p_expr0.add_argument(
        "--proposal-threshold",
        type=float,
        default=convert_expressions.DEFAULT_PROPOSAL_THRESHOLD,
        help=f"Proposal confidence threshold (default: {convert_expressions.DEFAULT_PROPOSAL_THRESHOLD}).",
    )
    p_expr0.add_argument(
        "--indent",
        type=int,
        default=2,
        help="JSON indentation spaces (default: 2).",
    )
    p_expr0.set_defaults(handler=_cmd_expressions_v0)

    # 7. expression-fill (convert_expression_fill.py)
    p_fill = subparsers.add_parser(
        "expression-fill",
        help="Synthesize missing VRM 1.0 expression presets (convert_expression_fill).",
        description="Fill missing VRM 1.0 expression presets by synthesizing morph target binds.",
    )
    p_fill.add_argument(
        "input",
        help="Input glTF JSON (.gltf/.json) or GLB/VRM (.vrm/.glb) file path.",
    )
    p_fill.add_argument(
        "-o",
        "--output",
        required=True,
        help="Required output path for filled glTF JSON or GLB/VRM (matches input format; must differ from input).",
    )
    p_fill.add_argument(
        "-r",
        "--report",
        default=None,
        help="Optional output path for the expression fill report JSON.",
    )
    p_fill.add_argument(
        "--rules",
        default=None,
        help=f"Expression synthesis rules JSON path (default: {convert_expression_fill.DEFAULT_RULES_PATH}).",
    )
    p_fill.add_argument(
        "--mapping-report",
        default=None,
        help="Optional mapping report JSON produced by the expressions stage.",
    )
    p_fill.add_argument(
        "--indent",
        type=int,
        default=2,
        help="JSON indentation spaces (default: 2).",
    )
    p_fill.set_defaults(handler=_cmd_expression_fill)

    # 8. mtoon (convert_mtoon.py)
    p_mtoon = subparsers.add_parser(
        "mtoon",
        help="Convert standard glTF 2.0 PBR materials to VRM 1.0 MToon (convert_mtoon).",
        description="Convert standard glTF 2.0 materials to VRM 1.0 VRMC_materials_mtoon.",
    )
    p_mtoon.add_argument(
        "input",
        help="Input glTF JSON (.gltf/.json) or GLB/VRM (.vrm/.glb) file path.",
    )
    p_mtoon.add_argument(
        "-o",
        "--output",
        required=True,
        help="Required output path for MToon-converted glTF JSON or GLB/VRM (matches input format; must differ from input).",
    )
    p_mtoon.add_argument(
        "-r",
        "--report",
        default=None,
        help="Optional output path for the MToon conversion diff report JSON.",
    )
    p_mtoon.add_argument(
        "--shade-darken",
        type=float,
        default=convert_mtoon.DEFAULT_SHADE_DARKEN_FACTOR,
        help=f"Scale factor to derive shadeColorFactor from baseColorFactor (default: {convert_mtoon.DEFAULT_SHADE_DARKEN_FACTOR}).",
    )
    p_mtoon.add_argument(
        "--shading-shift",
        type=float,
        default=convert_mtoon.DEFAULT_SHADING_SHIFT_FACTOR,
        help=f"MToon shadingShiftFactor in [-1.0, 1.0] (default: {convert_mtoon.DEFAULT_SHADING_SHIFT_FACTOR}).",
    )
    p_mtoon.add_argument(
        "--shading-toony",
        type=float,
        default=convert_mtoon.DEFAULT_SHADING_TOONY_FACTOR,
        help=f"MToon shadingToonyFactor in [0.0, 1.0] (default: {convert_mtoon.DEFAULT_SHADING_TOONY_FACTOR}).",
    )
    p_mtoon.add_argument(
        "--gi-equalization",
        type=float,
        default=convert_mtoon.DEFAULT_GI_EQUALIZATION_FACTOR,
        help=f"MToon giEqualizationFactor in [0.0, 1.0] (default: {convert_mtoon.DEFAULT_GI_EQUALIZATION_FACTOR}).",
    )
    p_mtoon.add_argument(
        "--outline-mode",
        choices=sorted(convert_mtoon.VALID_OUTLINE_WIDTH_MODES),
        default=convert_mtoon.DEFAULT_OUTLINE_WIDTH_MODE,
        help=f"MToon outlineWidthMode for non-BLEND materials (default: {convert_mtoon.DEFAULT_OUTLINE_WIDTH_MODE}).",
    )
    p_mtoon.add_argument(
        "--outline-width",
        type=float,
        default=convert_mtoon.DEFAULT_OUTLINE_WIDTH_FACTOR,
        help=f"MToon outlineWidthFactor (default: {convert_mtoon.DEFAULT_OUTLINE_WIDTH_FACTOR}).",
    )
    p_mtoon.add_argument(
        "--outline-darken",
        type=float,
        default=convert_mtoon.DEFAULT_OUTLINE_COLOR_DARKEN_FACTOR,
        help=f"Scale factor to derive outlineColorFactor from shadeColorFactor (default: {convert_mtoon.DEFAULT_OUTLINE_COLOR_DARKEN_FACTOR}).",
    )
    p_mtoon.add_argument(
        "--indent",
        type=int,
        default=2,
        help="JSON indentation spaces (default: 2).",
    )
    p_mtoon.set_defaults(handler=_cmd_mtoon)

    # 9. annotate (convert_annotate.py)
    p_ann = subparsers.add_parser(
        "annotate",
        help="Auto-generate VRM 1.0 firstPerson and body colliders (convert_annotate).",
        description="Auto-generate VRM 1.0 firstPerson meshAnnotations and SpringBone body colliders.",
    )
    p_ann.add_argument(
        "input",
        help=(
            "Input glTF JSON (.gltf/.json) or GLB/VRM (.vrm/.glb) file path "
            "(GLB input uses JSON hierarchy and bone-length fallback without reading binary buffers)."
        ),
    )
    p_ann.add_argument(
        "-o",
        "--output",
        required=True,
        help="Required output path for annotated glTF JSON or GLB/VRM (matches input format; must differ from input).",
    )
    p_ann.add_argument(
        "-r",
        "--report",
        default=None,
        help="Optional output path for the annotation basis report JSON.",
    )
    p_ann.add_argument(
        "--text-report",
        default=None,
        help="Optional output path for a human-readable text summary report.",
    )
    p_ann.add_argument(
        "--config",
        default=None,
        help=f"External thresholds JSON config path (default: {convert_annotate.DEFAULT_CONFIG_PATH}).",
    )
    p_ann.add_argument(
        "--no-first-person",
        action="store_true",
        help="Disable firstPerson meshAnnotation generation.",
    )
    p_ann.add_argument(
        "--no-colliders",
        action="store_true",
        help="Disable SpringBone body collider generation.",
    )
    p_ann.add_argument(
        "--indent",
        type=int,
        default=2,
        help="JSON indentation spaces (default: 2).",
    )
    p_ann.set_defaults(handler=_cmd_annotate)

    # 10. springbone (convert_springbone.py)
    p_sb = subparsers.add_parser(
        "springbone",
        help="Auto-generate VRM 1.0 VRMC_springBone springs (convert_springbone).",
        description="Auto-generate VRM 1.0 VRMC_springBone springs with initial joint parameters.",
    )
    p_sb.add_argument(
        "input",
        help="Input glTF JSON (.gltf/.json) or GLB/VRM (.vrm/.glb) file path.",
    )
    p_sb.add_argument(
        "-o",
        "--output",
        required=True,
        help="Required output path for glTF JSON or GLB/VRM with SpringBone springs (matches input format; must differ from input).",
    )
    p_sb.add_argument(
        "-r",
        "--report",
        default=None,
        help="Optional output path for the SpringBone rationale report JSON.",
    )
    p_sb.add_argument(
        "--text-report",
        default=None,
        help="Optional output path for a human-readable text rationale summary.",
    )
    p_sb.add_argument(
        "--presets",
        "--config",
        dest="presets",
        default=None,
        help=f"External SpringBone presets JSON path (default: {convert_springbone.DEFAULT_PRESETS_PATH}).",
    )
    p_sb.add_argument(
        "--categories",
        default=None,
        help="Optional comma-separated whitelist of preset categories (e.g. hair,skirt).",
    )
    p_sb.add_argument(
        "--overrides",
        default=None,
        help="Optional user overrides JSON file path (schema_version 1).",
    )
    p_sb.add_argument(
        "--no-link-colliders",
        action="store_true",
        help="Do not link existing VRMC_springBone colliderGroups on generated springs.",
    )
    p_sb.add_argument(
        "--indent",
        type=int,
        default=2,
        help="JSON indentation spaces (default: 2).",
    )
    p_sb.set_defaults(handler=_cmd_springbone)

    # 11. skirt-collider (convert_skirt_collider.py)
    p_skirt = subparsers.add_parser(
        "skirt-collider",
        help="Generate leg-interference-aware skirt colliders (convert_skirt_collider).",
        description="Detect skirt chains under hips and generate leg-interference-aware VRMC_springBone colliders.",
    )
    p_skirt.add_argument(
        "input",
        help="Input glTF JSON (.gltf/.json) or GLB/VRM (.vrm/.glb) file path.",
    )
    p_skirt.add_argument(
        "-o",
        "--output",
        required=True,
        help="Required output path for glTF JSON or GLB/VRM with skirt colliders (matches input format; must differ from input).",
    )
    p_skirt.add_argument(
        "-r",
        "--report",
        default=None,
        help="Optional output path for the skirt collider basis report JSON.",
    )
    p_skirt.add_argument(
        "--text-report",
        default=None,
        help="Optional output path for a human-readable text summary report.",
    )
    p_skirt.add_argument(
        "--config",
        default=None,
        help=f"External thresholds JSON config path (default: {convert_skirt_collider.DEFAULT_CONFIG_PATH}).",
    )
    p_skirt.add_argument(
        "--indent",
        type=int,
        default=2,
        help="JSON indentation spaces (default: 2).",
    )
    p_skirt.set_defaults(handler=_cmd_skirt_collider)

    # 12. version (convert_version.py)
    p_ver = subparsers.add_parser(
        "version",
        help="Convert glTF JSON or GLB/VRM between VRM 0.x and VRM 1.0 (convert_version).",
        description="Bidirectional VRM 0.x (VRM) <-> VRM 1.0 (VRMC_vrm, VRMC_springBone) conversion.",
    )
    p_ver.add_argument(
        "input",
        help="Input glTF JSON (.gltf/.json) or GLB/VRM (.vrm/.glb) file path.",
    )
    p_ver.add_argument(
        "-o",
        "--output",
        required=True,
        help="Required output path for version-converted glTF JSON or GLB/VRM (matches input format; must differ from input).",
    )
    p_ver.add_argument(
        "--to",
        "--target",
        dest="target",
        default="auto",
        help="Target VRM version: '1.0', '0.x', or 'auto' (default: auto-toggle).",
    )
    p_ver.add_argument(
        "-r",
        "--report",
        default=None,
        help="Optional output path for the version conversion report JSON.",
    )
    p_ver.add_argument(
        "--text-report",
        default=None,
        help="Optional output path for a human-readable text report.",
    )
    p_ver.add_argument(
        "--mapping",
        "--config",
        dest="mapping",
        default=None,
        help=f"External version mapping JSON path (default: {convert_version.DEFAULT_MAPPING_PATH}).",
    )
    p_ver.add_argument(
        "--indent",
        type=int,
        default=2,
        help="JSON indentation spaces (default: 2).",
    )
    p_ver.set_defaults(handler=_cmd_version)

    # 13. pmx (convert_pmx.py)
    p_pmx = subparsers.add_parser(
        "pmx",
        help="Experimental: convert a PMX (MikuMikuDance) model to VRM 1.0 (convert_pmx).",
        description=(
            "Experimental PMX 2.0/2.1 to VRM 1.0 conversion. The model must come with readable "
            "terms of use, and the check cannot be skipped. Usage permissions in the output are "
            "set to the strictest values."
        ),
    )
    p_pmx.add_argument("input", help="Input .pmx file; textures and terms are read from its folder.")
    p_pmx.add_argument("-o", "--output", required=True, help="Required output path (.vrm or .glb).")
    p_pmx.add_argument("-r", "--report", default=None, help="Optional output path for the report JSON.")
    p_pmx.add_argument(
        "--bundled",
        nargs="+",
        default=None,
        help="More files that came with the model, such as a readme in the parent folder.",
    )
    p_pmx.add_argument("--author", default=None, help="Model author to write into the VRM meta.")
    p_pmx.add_argument(
        "--indent", type=int, default=2, help="JSON indentation spaces (default: 2)."
    )
    p_pmx.set_defaults(handler=_cmd_pmx)

    return parser


_HANDLED_ERRORS = (
    HimorogiCLIError,
    glb_io.GlbError,
    vrm_lint.LintError,
    vrm_output_verify.VerifyError,
    convert_rules.RuleLoadError,
    convert_apply.InputValidationError,
    convert_batch.BatchValidationError,
    convert_batch.OutputCollisionError,
    convert_twist.TwistConversionError,
    convert_expressions.ExpressionDictionaryError,
    convert_expressions.ExpressionMappingError,
    convert_expressions_v0.V0PresetMappingError,
    convert_expressions_v0.ExpressionV0MappingError,
    convert_expression_fill.ExpressionSynthesisRulesError,
    convert_expression_fill.ExpressionFillError,
    convert_mtoon.MToonValidationError,
    convert_annotate.AnnotateError,
    convert_springbone.SpringBoneError,
    himorogi_overrides.OverrideError,
    convert_skirt_collider.SkirtColliderError,
    convert_version.VersionConversionError,
    OSError,
)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point.

    Returns:
        ``0`` (``EXIT_OK``) on success,
        ``1`` (``EXIT_PARTIAL_OR_LINT_ERROR``) on lint error findings with
        ``--fail-on-error`` or batch partial failure,
        ``2`` (``EXIT_INPUT_ERROR``) on validation, path collision, or I/O error.
    """
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        return int(args.handler(args))
    except _HANDLED_ERRORS as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return EXIT_INPUT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
