"""PMX terms gate x terms dictionary linking (matching) module.

Matches extracted terms records from pmx_terms_gate.py (GateResult / judgement
dict / JSON) against a PMX terms dictionary (JSONL or JSON) using:
  1. Exact SHA-256 match against verbatim clause quotes.
  2. Normalized-text match using whitespace and newline normalization ONLY,
     applied strictly to a matching copy (original text is never modified, and
     the result explicitly records that normalization was applied).
  3. No match -> explicitly reported as unknown (never guessed as known).

Matching only: never alters the gate verdict. Strictly read-only on input
files, Python standard library only, no network access.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
from enum import Enum
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Any, Mapping, Sequence


NORMALIZATION_RULE_WHITESPACE_NEWLINE = "whitespace_and_newline_only"

_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_WHITESPACE_RE = re.compile(r"\s+")


class LinkStatus(str, Enum):
    OK = "ok"
    ERROR = "error"


class MatchStatus(str, Enum):
    KNOWN = "known"
    UNKNOWN = "unknown"


MATCH_STATUS_JA: dict[MatchStatus, str] = {
    MatchStatus.KNOWN: "既知",
    MatchStatus.UNKNOWN: "未知",
}


class MatchType(str, Enum):
    EXACT_SHA256 = "exact_sha256"
    NORMALIZED_TEXT = "normalized_text"
    NO_MATCH = "no_match"


class ErrorCode(str, Enum):
    INVALID_GATE_RESULT = "invalid_gate_result"
    INVALID_DICTIONARY = "invalid_dictionary"
    IO_ERROR = "io_error"


class LinkInputError(ValueError):
    """Raised by low-level loaders when gate result or dictionary input is invalid."""

    def __init__(self, error_code: ErrorCode, message: str) -> None:
        super().__init__(message)
        self.error_code = error_code


def sha256_text(text: str) -> str:
    """Return hex SHA-256 of text encoded as UTF-8 (matches pmx_terms_gate)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalize_whitespace_and_newlines(text: str) -> str:
    """Return a whitespace- and newline-normalized copy of text for matching only.

    Normalization rules (whitespace and newlines ONLY):
      - Converts CRLF (\r\n) and CR (\r) line endings to LF (\n).
      - Collapses any contiguous whitespace characters (spaces, tabs, newlines,
        Unicode spaces such as full-width U+3000) to a single ASCII space.
      - Strips leading and trailing whitespace.

    No non-whitespace characters (case, width, punctuation, kanji, kana) are
    altered, and the original input string is never mutated.
    """
    working_copy = text.replace("\r\n", "\n").replace("\r", "\n")
    return _WHITESPACE_RE.sub(" ", working_copy).strip()


def _read_utf8_readonly(path: Path, *, error_code_on_decode: ErrorCode, label: str) -> str:
    """Read a file strictly in read-only binary mode and decode as UTF-8."""
    try:
        with path.open("rb") as fh:
            raw_bytes = fh.read()
    except OSError as exc:
        raise LinkInputError(ErrorCode.IO_ERROR, f"Failed to read {label} '{path}': {exc}") from exc

    try:
        return raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise LinkInputError(
            error_code_on_decode,
            f"Invalid UTF-8 encoding in {label} '{path}': {exc}",
        ) from exc


def _optional_str(mapping: Mapping[str, Any] | None, key: str) -> str | None:
    if mapping is None:
        return None
    val = mapping.get(key)
    if val is None:
        return None
    if isinstance(val, str):
        return val
    return None


@dataclass(frozen=True)
class DictClauseRef:
    """Reference to a matched dictionary record and clause."""

    record_id: str
    clause_index: int
    category: str | None = None
    sub_tag: str | None = None
    clause_verdict: str | None = None
    quote_language: str | None = None
    quote_sha256: str = ""
    model_name: str | None = None
    model_author: str | None = None
    character: str | None = None
    source_channel: str | None = None
    listing_url: str | None = None
    terms_source_type: str | None = None
    terms_date: str | None = None
    review_status: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RecordMatchResult:
    """Matching result for a single gate TermsRecord."""

    terms_record_id: str
    source_type: str
    origin: str
    classification: str
    sha256: str
    status: str
    status_ja: str
    match_type: str
    normalization_applied: bool
    normalization_rule: str | None
    matched_entries: list[DictClauseRef] = field(default_factory=list)
    matched_record_ids: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "terms_record_id": self.terms_record_id,
            "source_type": self.source_type,
            "origin": self.origin,
            "classification": self.classification,
            "sha256": self.sha256,
            "status": self.status,
            "status_ja": self.status_ja,
            "match_type": self.match_type,
            "normalization_applied": self.normalization_applied,
            "normalization_rule": self.normalization_rule,
            "matched_record_ids": list(self.matched_record_ids),
            "matched_entries": [entry.to_dict() for entry in self.matched_entries],
            "notes": list(self.notes),
        }


def _empty_summary() -> dict[str, int]:
    return {
        "total_records": 0,
        "known_count": 0,
        "exact_sha256_count": 0,
        "normalized_text_count": 0,
        "unknown_count": 0,
    }


@dataclass
class LinkResult:
    """Top-level result of linking a gate result against a terms dictionary."""

    status: str
    error_code: str | None
    errors: list[str]
    gate_verdict: str | None
    gate_verdict_ja: str | None
    gate_source: str | None
    gate_reason_code: str | None
    verdict_modified: bool = False
    dictionary_stats: dict[str, int] | None = None
    summary: dict[str, int] = field(default_factory=_empty_summary)
    record_matches: list[RecordMatchResult] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "error_code": self.error_code,
            "errors": list(self.errors),
            "gate_verdict": self.gate_verdict,
            "gate_verdict_ja": self.gate_verdict_ja,
            "gate_source": self.gate_source,
            "gate_reason_code": self.gate_reason_code,
            "verdict_modified": self.verdict_modified,
            "dictionary_stats": (
                dict(self.dictionary_stats) if self.dictionary_stats is not None else None
            ),
            "summary": dict(self.summary),
            "record_matches": [rec.to_dict() for rec in self.record_matches],
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)


class TermsDictionary:
    """In-memory read-only index of dictionary clause quotes."""

    def __init__(
        self,
        *,
        record_count: int,
        indexed_clause_count: int,
        skipped_empty_clause_count: int,
        by_sha256: dict[str, list[DictClauseRef]],
        by_normalized: dict[str, list[DictClauseRef]],
    ) -> None:
        self.record_count = record_count
        self.indexed_clause_count = indexed_clause_count
        self.skipped_empty_clause_count = skipped_empty_clause_count
        self._by_sha256 = by_sha256
        self._by_normalized = by_normalized

    @property
    def stats(self) -> dict[str, int]:
        return {
            "record_count": self.record_count,
            "indexed_clause_count": self.indexed_clause_count,
            "skipped_empty_clause_count": self.skipped_empty_clause_count,
        }

    def lookup_exact_sha256(self, digest: str) -> list[DictClauseRef]:
        return list(self._by_sha256.get(digest.lower(), ()))

    def lookup_normalized_text(self, normalized_text: str) -> list[DictClauseRef]:
        if not normalized_text:
            return []
        return list(self._by_normalized.get(normalized_text, ()))

    @classmethod
    def from_records(cls, records: Sequence[Mapping[str, Any]]) -> TermsDictionary:
        if not isinstance(records, Sequence) or isinstance(records, (str, bytes, bytearray)):
            raise LinkInputError(
                ErrorCode.INVALID_DICTIONARY,
                "Dictionary records must be a sequence of record objects.",
            )

        by_sha256: dict[str, list[DictClauseRef]] = {}
        by_normalized: dict[str, list[DictClauseRef]] = {}
        indexed_clause_count = 0
        skipped_empty_clause_count = 0

        for rec_idx, rec in enumerate(records):
            if not isinstance(rec, Mapping):
                raise LinkInputError(
                    ErrorCode.INVALID_DICTIONARY,
                    f"Dictionary record at index {rec_idx} must be a JSON object.",
                )

            record_id = rec.get("record_id")
            if not isinstance(record_id, str) or not record_id.strip():
                raise LinkInputError(
                    ErrorCode.INVALID_DICTIONARY,
                    f"Dictionary record at index {rec_idx} is missing a non-empty string 'record_id'.",
                )

            clauses = rec.get("clauses")
            if not isinstance(clauses, list):
                raise LinkInputError(
                    ErrorCode.INVALID_DICTIONARY,
                    f"Dictionary record '{record_id}' (index {rec_idx}) is missing list field 'clauses'.",
                )

            model_info = rec.get("model")
            if model_info is not None and not isinstance(model_info, Mapping):
                raise LinkInputError(
                    ErrorCode.INVALID_DICTIONARY,
                    f"Dictionary record '{record_id}' field 'model' must be an object or null.",
                )

            source_info = rec.get("source")
            if source_info is not None and not isinstance(source_info, Mapping):
                raise LinkInputError(
                    ErrorCode.INVALID_DICTIONARY,
                    f"Dictionary record '{record_id}' field 'source' must be an object or null.",
                )

            terms_source_info = rec.get("terms_source")
            if terms_source_info is not None and not isinstance(terms_source_info, Mapping):
                raise LinkInputError(
                    ErrorCode.INVALID_DICTIONARY,
                    f"Dictionary record '{record_id}' field 'terms_source' must be an object or null.",
                )

            review_status = _optional_str(rec, "review_status")
            model_name = _optional_str(model_info, "name")
            model_author = _optional_str(model_info, "author")
            character = _optional_str(model_info, "character")
            source_channel = _optional_str(source_info, "channel")
            listing_url = _optional_str(source_info, "listing_url")
            terms_source_type = _optional_str(terms_source_info, "type")
            terms_date = _optional_str(terms_source_info, "terms_date")

            for clause_idx, clause in enumerate(clauses):
                if not isinstance(clause, Mapping):
                    raise LinkInputError(
                        ErrorCode.INVALID_DICTIONARY,
                        f"Dictionary record '{record_id}' clause[{clause_idx}] must be an object.",
                    )

                quote = clause.get("quote")
                if quote is not None and not isinstance(quote, str):
                    raise LinkInputError(
                        ErrorCode.INVALID_DICTIONARY,
                        f"Dictionary record '{record_id}' clause[{clause_idx}] field 'quote' must be a string or null.",
                    )

                if quote is None or quote == "":
                    skipped_empty_clause_count += 1
                    continue

                normalized_copy = normalize_whitespace_and_newlines(quote)
                if not normalized_copy:
                    skipped_empty_clause_count += 1
                    continue

                quote_digest = sha256_text(quote)
                ref = DictClauseRef(
                    record_id=record_id,
                    clause_index=clause_idx,
                    category=_optional_str(clause, "category"),
                    sub_tag=_optional_str(clause, "sub_tag"),
                    clause_verdict=_optional_str(clause, "verdict"),
                    quote_language=_optional_str(clause, "quote_language"),
                    quote_sha256=quote_digest,
                    model_name=model_name,
                    model_author=model_author,
                    character=character,
                    source_channel=source_channel,
                    listing_url=listing_url,
                    terms_source_type=terms_source_type,
                    terms_date=terms_date,
                    review_status=review_status,
                )
                by_sha256.setdefault(quote_digest, []).append(ref)
                by_normalized.setdefault(normalized_copy, []).append(ref)
                indexed_clause_count += 1

        return cls(
            record_count=len(records),
            indexed_clause_count=indexed_clause_count,
            skipped_empty_clause_count=skipped_empty_clause_count,
            by_sha256=by_sha256,
            by_normalized=by_normalized,
        )

    @classmethod
    def from_json_text(cls, raw_text: str, *, source_label: str = "<string>") -> TermsDictionary:
        return parse_dictionary_text(raw_text, source_label=source_label)

    @classmethod
    def from_file(cls, path: Path | str) -> TermsDictionary:
        file_path = Path(path)
        raw_text = _read_utf8_readonly(
            file_path,
            error_code_on_decode=ErrorCode.INVALID_DICTIONARY,
            label="dictionary file",
        )
        return parse_dictionary_text(raw_text, source_label=str(file_path))


def _records_from_parsed_json(parsed: Any, *, source_label: str) -> list[Mapping[str, Any]]:
    if isinstance(parsed, list):
        return parsed
    if isinstance(parsed, Mapping):
        if "records" in parsed and "record_id" not in parsed:
            inner = parsed["records"]
            if not isinstance(inner, list):
                raise LinkInputError(
                    ErrorCode.INVALID_DICTIONARY,
                    f"Dictionary wrapper '{source_label}' field 'records' must be a list.",
                )
            return inner
        if "record_id" in parsed and "clauses" in parsed:
            return [parsed]
        raise LinkInputError(
            ErrorCode.INVALID_DICTIONARY,
            (
                f"Dictionary JSON object in '{source_label}' must either contain 'records' (list) "
                "or be a single dictionary record with 'record_id' and 'clauses'."
            ),
        )
    raise LinkInputError(
        ErrorCode.INVALID_DICTIONARY,
        f"Dictionary JSON in '{source_label}' must be a JSONL stream, a list of records, or a record object.",
    )


def parse_dictionary_text(raw_text: str, *, source_label: str = "<string>") -> TermsDictionary:
    """Parse dictionary content from JSONL, JSON array, wrapper object, or single record JSON."""
    if not isinstance(raw_text, str):
        raise LinkInputError(ErrorCode.INVALID_DICTIONARY, "Dictionary text must be a string.")

    stripped = raw_text.strip()
    if not stripped:
        raise LinkInputError(
            ErrorCode.INVALID_DICTIONARY,
            f"Dictionary input '{source_label}' is empty.",
        )

    # First try standard JSON (handles JSON list, wrapper object, or single-line record).
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as full_exc:
        # Fall back to JSON Lines (JSONL): one JSON object per non-blank line.
        records: list[Mapping[str, Any]] = []
        non_blank_lines = [
            (line_no, line)
            for line_no, line in enumerate(raw_text.splitlines(), start=1)
            if line.strip()
        ]
        if len(non_blank_lines) <= 1:
            raise LinkInputError(
                ErrorCode.INVALID_DICTIONARY,
                f"Malformed dictionary JSON in '{source_label}': {full_exc}",
            ) from full_exc

        for line_no, line in non_blank_lines:
            try:
                item = json.loads(line)
            except json.JSONDecodeError as line_exc:
                raise LinkInputError(
                    ErrorCode.INVALID_DICTIONARY,
                    f"Malformed dictionary JSONL in '{source_label}' at line {line_no}: {line_exc}",
                ) from line_exc
            if not isinstance(item, Mapping):
                raise LinkInputError(
                    ErrorCode.INVALID_DICTIONARY,
                    f"Dictionary JSONL line {line_no} in '{source_label}' must be a JSON object.",
                )
            records.append(item)

        return TermsDictionary.from_records(records)

    records = _records_from_parsed_json(parsed, source_label=source_label)
    return TermsDictionary.from_records(records)


def load_dictionary(
    source: TermsDictionary | Path | str | Sequence[Mapping[str, Any]] | Mapping[str, Any],
) -> TermsDictionary:
    """Load and validate a TermsDictionary from a file path, dict, record list, or existing instance."""
    if isinstance(source, TermsDictionary):
        return source
    if isinstance(source, (Path, str)):
        return TermsDictionary.from_file(source)
    if isinstance(source, Mapping):
        records = _records_from_parsed_json(source, source_label="<mapping>")
        return TermsDictionary.from_records(records)
    if isinstance(source, Sequence) and not isinstance(source, (bytes, bytearray)):
        return TermsDictionary.from_records(source)
    raise LinkInputError(
        ErrorCode.INVALID_DICTIONARY,
        f"Unsupported dictionary input type: {type(source).__name__}",
    )


def _validate_gate_result_mapping(data: Any, *, source_label: str) -> dict[str, Any]:
    if not isinstance(data, Mapping):
        raise LinkInputError(
            ErrorCode.INVALID_GATE_RESULT,
            f"Gate result in '{source_label}' must be a JSON object.",
        )

    verdict = data.get("verdict")
    if not isinstance(verdict, str) or not verdict.strip():
        raise LinkInputError(
            ErrorCode.INVALID_GATE_RESULT,
            f"Gate result in '{source_label}' is missing a non-empty string 'verdict'.",
        )

    for opt_key in ("verdict_ja", "source", "reason_code"):
        opt_val = data.get(opt_key)
        if opt_val is not None and not isinstance(opt_val, str):
            raise LinkInputError(
                ErrorCode.INVALID_GATE_RESULT,
                f"Gate result field '{opt_key}' in '{source_label}' must be a string or null.",
            )

    if "terms_records" not in data:
        raise LinkInputError(
            ErrorCode.INVALID_GATE_RESULT,
            f"Gate result in '{source_label}' is missing required list field 'terms_records'.",
        )

    raw_records = data["terms_records"]
    if not isinstance(raw_records, list):
        raise LinkInputError(
            ErrorCode.INVALID_GATE_RESULT,
            f"Gate result field 'terms_records' in '{source_label}' must be a list.",
        )

    validated_records: list[dict[str, Any]] = []
    for idx, raw_rec in enumerate(raw_records):
        rec_map: Any
        if isinstance(raw_rec, Mapping):
            rec_map = raw_rec
        elif hasattr(raw_rec, "to_dict") and callable(raw_rec.to_dict):
            rec_map = raw_rec.to_dict()
        else:
            raise LinkInputError(
                ErrorCode.INVALID_GATE_RESULT,
                f"Gate result terms_records[{idx}] in '{source_label}' must be an object.",
            )

        if not isinstance(rec_map, Mapping):
            raise LinkInputError(
                ErrorCode.INVALID_GATE_RESULT,
                f"Gate result terms_records[{idx}] in '{source_label}' must be an object.",
            )

        if "text" not in rec_map or not isinstance(rec_map["text"], str):
            raise LinkInputError(
                ErrorCode.INVALID_GATE_RESULT,
                f"Gate result terms_records[{idx}] in '{source_label}' is missing string field 'text'.",
            )
        text = rec_map["text"]
        computed_sha256 = sha256_text(text)

        if "sha256" in rec_map:
            raw_sha = rec_map["sha256"]
            if not isinstance(raw_sha, str) or not _SHA256_HEX_RE.match(raw_sha):
                raise LinkInputError(
                    ErrorCode.INVALID_GATE_RESULT,
                    f"Gate result terms_records[{idx}] in '{source_label}' has invalid 'sha256' (expected 64 hex chars).",
                )
            if raw_sha.lower() != computed_sha256:
                raise LinkInputError(
                    ErrorCode.INVALID_GATE_RESULT,
                    (
                        f"Gate result terms_records[{idx}] in '{source_label}' has 'sha256' mismatch "
                        f"with UTF-8 encoding of 'text' (given={raw_sha.lower()}, computed={computed_sha256})."
                    ),
                )
            rec_sha256 = raw_sha.lower()
        else:
            rec_sha256 = computed_sha256

        for field_name in ("id", "source_type", "origin", "classification"):
            fval = rec_map.get(field_name)
            if fval is not None and not isinstance(fval, str):
                raise LinkInputError(
                    ErrorCode.INVALID_GATE_RESULT,
                    f"Gate result terms_records[{idx}] field '{field_name}' in '{source_label}' must be a string or null.",
                )

        validated_records.append(
            {
                "id": rec_map.get("id") or f"record:{idx}",
                "source_type": rec_map.get("source_type") or "",
                "origin": rec_map.get("origin") or "",
                "classification": rec_map.get("classification") or "",
                "text": text,
                "sha256": rec_sha256,
            }
        )

    return {
        "verdict": verdict,
        "verdict_ja": data.get("verdict_ja"),
        "source": data.get("source"),
        "reason_code": data.get("reason_code"),
        "terms_records": validated_records,
    }


def parse_gate_result_text(raw_text: str, *, source_label: str = "<string>") -> dict[str, Any]:
    """Parse and validate a gate result JSON string."""
    if not isinstance(raw_text, str):
        raise LinkInputError(ErrorCode.INVALID_GATE_RESULT, "Gate result text must be a string.")
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise LinkInputError(
            ErrorCode.INVALID_GATE_RESULT,
            f"Malformed gate result JSON in '{source_label}': {exc}",
        ) from exc
    return _validate_gate_result_mapping(parsed, source_label=source_label)


def load_gate_result(source: Path | str | Mapping[str, Any] | Any) -> dict[str, Any]:
    """Load and validate a gate result from a file path, dict, or GateResult object."""
    if isinstance(source, (Path, str)):
        file_path = Path(source)
        raw_text = _read_utf8_readonly(
            file_path,
            error_code_on_decode=ErrorCode.INVALID_GATE_RESULT,
            label="gate result file",
        )
        return parse_gate_result_text(raw_text, source_label=str(file_path))

    if isinstance(source, Mapping):
        return _validate_gate_result_mapping(source, source_label="<mapping>")

    if hasattr(source, "to_dict") and callable(source.to_dict):
        converted = source.to_dict()
        return _validate_gate_result_mapping(converted, source_label=type(source).__name__)

    raise LinkInputError(
        ErrorCode.INVALID_GATE_RESULT,
        f"Unsupported gate result input type: {type(source).__name__}",
    )


def _unique_record_ids(entries: Sequence[DictClauseRef]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for entry in entries:
        if entry.record_id not in seen:
            seen.add(entry.record_id)
            ordered.append(entry.record_id)
    return ordered


def _match_single_record(
    record: Mapping[str, Any],
    dictionary: TermsDictionary,
) -> RecordMatchResult:
    text: str = record["text"]
    rec_sha256: str = record["sha256"]

    # Never match empty or whitespace-only text against any dictionary entry.
    normalized_copy = normalize_whitespace_and_newlines(text)
    if not text or not normalized_copy:
        return RecordMatchResult(
            terms_record_id=record["id"],
            source_type=record["source_type"],
            origin=record["origin"],
            classification=record["classification"],
            sha256=rec_sha256,
            status=MatchStatus.UNKNOWN.value,
            status_ja=MATCH_STATUS_JA[MatchStatus.UNKNOWN],
            match_type=MatchType.NO_MATCH.value,
            normalization_applied=False,
            normalization_rule=None,
            matched_entries=[],
            matched_record_ids=[],
            notes=["Empty or whitespace-only terms text is treated as unknown without matching."],
        )

    # 1. Exact SHA-256 match against verbatim dictionary quotes.
    exact_hits = dictionary.lookup_exact_sha256(rec_sha256)
    if exact_hits:
        return RecordMatchResult(
            terms_record_id=record["id"],
            source_type=record["source_type"],
            origin=record["origin"],
            classification=record["classification"],
            sha256=rec_sha256,
            status=MatchStatus.KNOWN.value,
            status_ja=MATCH_STATUS_JA[MatchStatus.KNOWN],
            match_type=MatchType.EXACT_SHA256.value,
            normalization_applied=False,
            normalization_rule=None,
            matched_entries=exact_hits,
            matched_record_ids=_unique_record_ids(exact_hits),
            notes=[],
        )

    # 2. Whitespace/newline-normalized text match on a copy only.
    norm_hits = dictionary.lookup_normalized_text(normalized_copy)
    if norm_hits:
        return RecordMatchResult(
            terms_record_id=record["id"],
            source_type=record["source_type"],
            origin=record["origin"],
            classification=record["classification"],
            sha256=rec_sha256,
            status=MatchStatus.KNOWN.value,
            status_ja=MATCH_STATUS_JA[MatchStatus.KNOWN],
            match_type=MatchType.NORMALIZED_TEXT.value,
            normalization_applied=True,
            normalization_rule=NORMALIZATION_RULE_WHITESPACE_NEWLINE,
            matched_entries=norm_hits,
            matched_record_ids=_unique_record_ids(norm_hits),
            notes=[
                "Matched after whitespace and newline normalization applied only to a matching copy; "
                "original terms text was not modified."
            ],
        )

    # 3. Unknown (no match; never guessed as known).
    return RecordMatchResult(
        terms_record_id=record["id"],
        source_type=record["source_type"],
        origin=record["origin"],
        classification=record["classification"],
        sha256=rec_sha256,
        status=MatchStatus.UNKNOWN.value,
        status_ja=MATCH_STATUS_JA[MatchStatus.UNKNOWN],
        match_type=MatchType.NO_MATCH.value,
        normalization_applied=False,
        normalization_rule=None,
        matched_entries=[],
        matched_record_ids=[],
        notes=["No exact sha256 or whitespace/newline-normalized match found in dictionary."],
    )


def match_gate_result(
    gate_result: Path | str | Mapping[str, Any] | Any,
    dictionary: TermsDictionary | Path | str | Sequence[Mapping[str, Any]] | Mapping[str, Any],
) -> LinkResult:
    """Match all TermsRecords in a gate result against a terms dictionary.

    Never mutates inputs and never alters the gate verdict.
    On malformed gate result JSON, malformed dictionary JSON/JSONL, or unreadable
    input files, consistently returns a LinkResult with status='error' and
    explicit reasons in errors (never crashes with an unhandled exception).
    """
    try:
        gate_data = load_gate_result(gate_result)
    except LinkInputError as exc:
        return LinkResult(
            status=LinkStatus.ERROR.value,
            error_code=exc.error_code.value,
            errors=[str(exc)],
            gate_verdict=None,
            gate_verdict_ja=None,
            gate_source=None,
            gate_reason_code=None,
            verdict_modified=False,
            dictionary_stats=None,
            summary=_empty_summary(),
            record_matches=[],
        )

    try:
        dict_index = load_dictionary(dictionary)
    except LinkInputError as exc:
        return LinkResult(
            status=LinkStatus.ERROR.value,
            error_code=exc.error_code.value,
            errors=[str(exc)],
            gate_verdict=gate_data["verdict"],
            gate_verdict_ja=gate_data["verdict_ja"],
            gate_source=gate_data["source"],
            gate_reason_code=gate_data["reason_code"],
            verdict_modified=False,
            dictionary_stats=None,
            summary=_empty_summary(),
            record_matches=[],
        )

    record_matches: list[RecordMatchResult] = []
    exact_count = 0
    normalized_count = 0
    unknown_count = 0

    for rec in gate_data["terms_records"]:
        matched = _match_single_record(rec, dict_index)
        record_matches.append(matched)
        if matched.match_type == MatchType.EXACT_SHA256.value:
            exact_count += 1
        elif matched.match_type == MatchType.NORMALIZED_TEXT.value:
            normalized_count += 1
        else:
            unknown_count += 1

    summary = {
        "total_records": len(record_matches),
        "known_count": exact_count + normalized_count,
        "exact_sha256_count": exact_count,
        "normalized_text_count": normalized_count,
        "unknown_count": unknown_count,
    }

    return LinkResult(
        status=LinkStatus.OK.value,
        error_code=None,
        errors=[],
        gate_verdict=gate_data["verdict"],
        gate_verdict_ja=gate_data["verdict_ja"],
        gate_source=gate_data["source"],
        gate_reason_code=gate_data["reason_code"],
        verdict_modified=False,
        dictionary_stats=dict_index.stats,
        summary=summary,
        record_matches=record_matches,
    )


def link_files(gate_result_path: Path | str, dictionary_path: Path | str) -> LinkResult:
    """Convenience wrapper to match a gate result JSON file against a dictionary JSON/JSONL file."""
    return match_gate_result(Path(gate_result_path), Path(dictionary_path))


def save_link_result(result: LinkResult, output_path: Path | str) -> Path:
    """Save LinkResult JSON to output_path as UTF-8 with LF newlines."""
    out_path = Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(result.to_json(indent=2) + "\n")
    return out_path


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pmx_terms_dict_link",
        description=(
            "Match extracted PMX gate TermsRecords against a PMX terms dictionary "
            "(exact sha256, whitespace/newline-normalized copy, or unknown). "
            "Does not alter the gate verdict."
        ),
    )
    parser.add_argument(
        "gate_result",
        help="Path to the gate result JSON file (GateResult.to_dict() format).",
    )
    parser.add_argument(
        "--dict",
        "--dictionary",
        dest="dictionary",
        required=True,
        help="Path to the terms dictionary file (JSONL or JSON).",
    )
    parser.add_argument(
        "--output",
        "-o",
        dest="output",
        default=None,
        help="Optional path to save the matching result JSON.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    gate_path = Path(args.gate_result)
    dict_path = Path(args.dictionary)

    # Guard against accidentally overwriting either input file via --output.
    if args.output is not None:
        out_path = Path(args.output)
        try:
            resolved_out = out_path.resolve()
            input_resolved = {gate_path.resolve(), dict_path.resolve()}
        except OSError:
            resolved_out = None
            input_resolved = set()
        if resolved_out is not None and resolved_out in input_resolved:
            err_result = LinkResult(
                status=LinkStatus.ERROR.value,
                error_code=ErrorCode.IO_ERROR.value,
                errors=[
                    f"Output path '{out_path}' must not point to an input file (inputs are strictly read-only)."
                ],
                gate_verdict=None,
                gate_verdict_ja=None,
                gate_source=None,
                gate_reason_code=None,
                verdict_modified=False,
                dictionary_stats=None,
                summary=_empty_summary(),
                record_matches=[],
            )
            print(err_result.to_json(indent=2))
            return 0

    result = link_files(gate_path, dict_path)

    if args.output is not None:
        try:
            save_link_result(result, args.output)
        except OSError as exc:
            err_result = LinkResult(
                status=LinkStatus.ERROR.value,
                error_code=ErrorCode.IO_ERROR.value,
                errors=[f"Failed to write output file '{args.output}': {exc}"],
                gate_verdict=result.gate_verdict,
                gate_verdict_ja=result.gate_verdict_ja,
                gate_source=result.gate_source,
                gate_reason_code=result.gate_reason_code,
                verdict_modified=False,
                dictionary_stats=result.dictionary_stats,
                summary=_empty_summary(),
                record_matches=[],
            )
            print(err_result.to_json(indent=2))
            return 0

    print(result.to_json(indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
