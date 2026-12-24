"""PMX terms gatekeeper (conversion eligibility check).

Inspects a PMX model file (or extracted metadata dict) together with its
bundled files to verify the provenance of terms of use before PMX->VRM
conversion. Strictly read-only on inputs, standard library only, no network.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
from enum import Enum
import fnmatch
import hashlib
import json
import math
from pathlib import Path
import re
import struct
import sys
from typing import Any, Mapping, Sequence


DEFAULT_PATTERNS_PATH = Path(__file__).resolve().parent / "readme_patterns.json"


class Verdict(str, Enum):
    CONVERTIBLE = "convertible"
    NOT_CONVERTIBLE = "not_convertible"
    NEEDS_CONFIRMATION = "needs_confirmation"


VERDICT_JA: dict[Verdict, str] = {
    Verdict.CONVERTIBLE: "可",
    Verdict.NOT_CONVERTIBLE: "不可",
    Verdict.NEEDS_CONFIRMATION: "要確認",
}


class TermsSource(str, Enum):
    README = "readme"
    EMBEDDED = "embedded"
    NONE = "none"


class TextClassification(str, Enum):
    TERMS = "terms"
    AMBIGUOUS = "ambiguous"
    NON_TERMS = "non_terms"
    EMPTY = "empty"
    UNDECODABLE = "undecodable"


class PmxParseError(ValueError):
    """Raised when a PMX binary or metadata dict cannot be parsed."""


@dataclass(frozen=True)
class PmxMetadata:
    version: float | None
    encoding: str | None
    model_name_jp: str = ""
    model_name_en: str = ""
    comment_jp: str = ""
    comment_en: str = ""
    extra_text_fields: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "version": self.version,
            "encoding": self.encoding,
            "model_name_jp": self.model_name_jp,
            "model_name_en": self.model_name_en,
            "comment_jp": self.comment_jp,
            "comment_en": self.comment_en,
        }
        if self.extra_text_fields:
            data["extra_text_fields"] = dict(self.extra_text_fields)
        return data


@dataclass
class TermsRecord:
    id: str
    source_type: str
    origin: str
    encoding: str | None
    classification: str
    matched_signals: list[str]
    text: str
    sha256: str
    saved_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class GateResult:
    verdict: str
    verdict_ja: str
    source: str
    reason_code: str
    grounds: list[str]
    terms_records: list[TermsRecord]
    terms_ref: dict[str, Any]
    pmx_metadata: dict[str, Any] | None
    inspected_bundled_files: list[str]
    matched_readme_files: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "verdict_ja": self.verdict_ja,
            "source": self.source,
            "reason_code": self.reason_code,
            "grounds": list(self.grounds),
            "terms_ref": dict(self.terms_ref),
            "terms_records": [rec.to_dict() for rec in self.terms_records],
            "pmx_metadata": self.pmx_metadata,
            "inspected_bundled_files": list(self.inspected_bundled_files),
            "matched_readme_files": list(self.matched_readme_files),
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)


REQUIRED_PATTERN_KEYS = (
    "allowed_extensions",
    "extensionless_names",
    "name_glob_patterns",
    "exclude_glob_patterns",
)


def load_readme_patterns(patterns_path: Path | str | None = None) -> dict[str, Any]:
    """Load readme filename matching rules from an external JSON file."""
    path = Path(patterns_path) if patterns_path is not None else DEFAULT_PATTERNS_PATH
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"Readme patterns JSON must be an object: {path}")
    for key in REQUIRED_PATTERN_KEYS:
        if key not in data or not isinstance(data[key], list):
            raise ValueError(f"Readme patterns JSON missing list key '{key}': {path}")
    if "case_insensitive" not in data:
        data["case_insensitive"] = True
    return data


def is_readme_filename(file_path: Path | str, patterns: Mapping[str, Any]) -> bool:
    """Return True if file_path matches the external readme filename patterns."""
    p = Path(file_path)
    name = p.name
    if not name:
        return False

    case_insensitive = bool(patterns.get("case_insensitive", True))
    cmp_name = name.lower() if case_insensitive else name
    cmp_stem = p.stem.lower() if case_insensitive else p.stem
    cmp_suffix = p.suffix.lower() if case_insensitive else p.suffix

    exclude_globs = [
        g.lower() if case_insensitive else g
        for g in patterns.get("exclude_glob_patterns", [])
    ]
    for pat in exclude_globs:
        if fnmatch.fnmatchcase(cmp_name, pat):
            return False

    name_globs = [
        g.lower() if case_insensitive else g
        for g in patterns.get("name_glob_patterns", [])
    ]

    if cmp_suffix == "":
        extensionless = [
            n.lower() if case_insensitive else n
            for n in patterns.get("extensionless_names", [])
        ]
        if cmp_name in extensionless:
            return True
        return any(fnmatch.fnmatchcase(cmp_name, pat) for pat in name_globs)

    allowed_exts = {
        ext.lower() if case_insensitive else ext
        for ext in patterns.get("allowed_extensions", [])
    }
    if cmp_suffix not in allowed_exts:
        return False

    return any(
        fnmatch.fnmatchcase(cmp_name, pat) or fnmatch.fnmatchcase(cmp_stem, pat)
        for pat in name_globs
    )


def _read_pmx_text_buf(
    data: bytes, offset: int, encoding_name: str, field_name: str
) -> tuple[str, int]:
    if offset + 4 > len(data):
        raise PmxParseError(
            f"Truncated PMX file while reading length for '{field_name}' at byte {offset}"
        )
    (byte_len,) = struct.unpack_from("<i", data, offset)
    offset += 4
    if byte_len < 0:
        raise PmxParseError(
            f"Invalid negative length ({byte_len}) for '{field_name}' at byte {offset - 4}"
        )
    if offset + byte_len > len(data):
        raise PmxParseError(
            f"Truncated PMX file while reading '{field_name}': "
            f"expected {byte_len} bytes, only {len(data) - offset} remaining"
        )
    raw = data[offset : offset + byte_len]
    if encoding_name == "utf-16-le" and (byte_len % 2 != 0):
        raise PmxParseError(
            f"Invalid UTF-16LE byte length ({byte_len}) for '{field_name}'"
        )
    try:
        text = raw.decode(encoding_name, errors="strict")
    except UnicodeDecodeError as exc:
        raise PmxParseError(
            f"Failed to decode '{field_name}' as {encoding_name}: {exc}"
        ) from exc
    return text, offset + byte_len


def parse_pmx_metadata(pmx_path: Path | str) -> PmxMetadata:
    """Parse header and model-info text fields from a PMX 2.0/2.1 binary file.

    Strictly read-only; raises PmxParseError on invalid or unreadable input.
    """
    path = Path(pmx_path)
    try:
        if not path.is_file():
            raise PmxParseError(f"PMX file not found or not a regular file: {path}")
        with path.open("rb") as fh:
            data = fh.read()
    except OSError as exc:
        raise PmxParseError(f"Unable to read PMX file '{path}': {exc}") from exc
    return parse_pmx_header(data)[0]


def parse_pmx_header(data: bytes) -> tuple[PmxMetadata, bytes, int]:
    """Parse the header of PMX bytes; also used by ``pmx_reader``.

    Returns (metadata, raw globals, offset of the vertex section).
    """
    if len(data) < 9:
        raise PmxParseError(
            f"PMX file too short ({len(data)} bytes); minimum header size is 9 bytes"
        )

    signature = data[0:4]
    if signature != b"PMX ":
        raise PmxParseError(
            f"Invalid PMX header signature: expected b'PMX ', got {signature!r}"
        )

    (version,) = struct.unpack_from("<f", data, 4)
    if not math.isfinite(version) or round(version, 1) not in (2.0, 2.1):
        raise PmxParseError(f"Unsupported PMX version: {version!r}")

    globals_count = data[8]
    if globals_count < 8:
        raise PmxParseError(
            f"Invalid PMX globals count: expected >= 8, got {globals_count}"
        )
    offset = 9 + globals_count
    if offset > len(data):
        raise PmxParseError(
            f"Truncated PMX globals section: expected {globals_count} bytes, "
            f"only {len(data) - 9} available"
        )

    encoding_flag = data[9]
    if encoding_flag == 0:
        encoding_name = "utf-16-le"
    elif encoding_flag == 1:
        encoding_name = "utf-8"
    else:
        raise PmxParseError(
            f"Unsupported PMX text encoding flag: {encoding_flag} (expected 0 or 1)"
        )

    model_name_jp, offset = _read_pmx_text_buf(data, offset, encoding_name, "model_name_jp")
    model_name_en, offset = _read_pmx_text_buf(data, offset, encoding_name, "model_name_en")
    comment_jp, offset = _read_pmx_text_buf(data, offset, encoding_name, "comment_jp")
    comment_en, offset = _read_pmx_text_buf(data, offset, encoding_name, "comment_en")

    metadata = PmxMetadata(
        version=round(version, 1),
        encoding=encoding_name,
        model_name_jp=model_name_jp,
        model_name_en=model_name_en,
        comment_jp=comment_jp,
        comment_en=comment_en,
    )
    return metadata, data[9 : 9 + globals_count], offset


def _extract_optional_str(mapping: Mapping[str, Any], keys: Sequence[str]) -> str:
    for key in keys:
        if key in mapping:
            val = mapping[key]
            if val is None:
                return ""
            if not isinstance(val, str):
                raise PmxParseError(
                    f"Metadata field '{key}' must be a string, got {type(val).__name__}"
                )
            return val
    return ""


def parse_metadata_dict(metadata: Mapping[str, Any]) -> PmxMetadata:
    """Validate and normalize an extracted PMX metadata mapping."""
    if not isinstance(metadata, Mapping):
        raise PmxParseError(
            f"Expected metadata mapping, got {type(metadata).__name__}"
        )

    model_name_jp = _extract_optional_str(
        metadata, ("model_name_jp", "model_name", "name_jp", "name")
    )
    model_name_en = _extract_optional_str(metadata, ("model_name_en", "name_en"))
    comment_jp = _extract_optional_str(
        metadata, ("comment_jp", "comment", "comment_local")
    )
    comment_en = _extract_optional_str(
        metadata, ("comment_en", "comment_universal")
    )

    version_val = metadata.get("version")
    if version_val is not None and not isinstance(version_val, (int, float)):
        raise PmxParseError(
            f"Metadata field 'version' must be numeric or null, got {type(version_val).__name__}"
        )
    encoding_val = metadata.get("encoding")
    if encoding_val is not None and not isinstance(encoding_val, str):
        raise PmxParseError(
            f"Metadata field 'encoding' must be a string or null, got {type(encoding_val).__name__}"
        )

    extra_fields: dict[str, str] = {}
    if "embedded_text" in metadata and metadata["embedded_text"] is not None:
        val = metadata["embedded_text"]
        if not isinstance(val, str):
            raise PmxParseError(
                f"Metadata field 'embedded_text' must be a string, got {type(val).__name__}"
            )
        extra_fields["embedded_text"] = val

    return PmxMetadata(
        version=float(version_val) if version_val is not None else None,
        encoding=encoding_val,
        model_name_jp=model_name_jp,
        model_name_en=model_name_en,
        comment_jp=comment_jp,
        comment_en=comment_en,
        extra_text_fields=extra_fields,
    )


def read_text_file_verbatim(file_path: Path | str) -> tuple[str, str]:
    """Read a text file strictly read-only without altering its text content.

    Returns (decoded_text, encoding_name). Raises OSError or UnicodeDecodeError.
    """
    path = Path(file_path)
    with path.open("rb") as fh:
        raw = fh.read()

    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", errors="strict"), "utf-8-sig"
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="strict"), "utf-16"

    last_err: UnicodeDecodeError | None = None
    for enc in ("utf-8", "cp932", "euc-jp", "utf-16"):
        try:
            return raw.decode(enc, errors="strict"), enc
        except UnicodeDecodeError as exc:
            last_err = exc

    assert last_err is not None
    raise last_err


TERMS_HEADING_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ja:利用規約", re.compile(r"利用規約")),
    ("ja:使用規約", re.compile(r"使用規約")),
    ("ja:モデル規約", re.compile(r"モデル規約")),
    ("ja:オンライン規約", re.compile(r"オンライン規約")),
    ("ja:規約", re.compile(r"規約")),
    ("ja:使用条件", re.compile(r"使用条件")),
    ("ja:利用条件", re.compile(r"利用条件")),
    ("ja:ライセンス", re.compile(r"ライセンス")),
    ("ja:利用許諾", re.compile(r"利用許諾")),
    ("ja:使用許諾", re.compile(r"使用許諾")),
    ("ja:著作権", re.compile(r"著作権")),
    ("ja:免責事項", re.compile(r"免責事項")),
    ("en:terms_of_use", re.compile(r"\bterms\s+of\s+(?:use|service)\b", re.IGNORECASE)),
    ("en:terms_and_conditions", re.compile(r"\bterms\s+and\s+conditions\b", re.IGNORECASE)),
    ("en:terms", re.compile(r"\bterms\b", re.IGNORECASE)),
    ("en:license", re.compile(r"\blicen[cs]e\b", re.IGNORECASE)),
    ("en:eula", re.compile(r"\beula\b", re.IGNORECASE)),
    ("en:copyright", re.compile(r"\bcopyright\b", re.IGNORECASE)),
    ("en:all_rights_reserved", re.compile(r"\ball\s+rights\s+reserved\b", re.IGNORECASE)),
    ("en:disclaimer", re.compile(r"\bdisclaimer\b", re.IGNORECASE)),
    ("en:guidelines", re.compile(r"\bguidelines?\b", re.IGNORECASE)),
)

RULE_CLAUSE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "redistribution",
        re.compile(
            r"再配布|二次配布|無断転載|転載|\bredistribut\w*\b|\bre-?upload\w*\b|\brepost\w*\b",
            re.IGNORECASE,
        ),
    ),
    (
        "commercial",
        re.compile(
            r"商用利用|非商用|商用|営利|金銭的利用|収益化|\bnon-?commercial\b|\bcommercial\s+use\b|\bmonetiz\w*\b",
            re.IGNORECASE,
        ),
    ),
    (
        "modification",
        re.compile(
            r"改変|改造|パーツ流用|パーツ取り|部品流用|\bmodif(?:y|ied|ication|ying)\b|\bedit(?:ing|ed|s)?\b|\bderivative\w*\b|\bkitbash\w*\b",
            re.IGNORECASE,
        ),
    ),
    (
        "conversion",
        re.compile(
            r"VRM変換|他形式(?:への)?変換|形式変換|コンバート|VRChat(?:への)?(?:持ち込み|利用|使用|変換)|VRM(?:への)?(?:変換|利用|使用)|\bconvert(?:ing)?\s+to\s+vrm\b|\bvrm\s+conversion\b",
            re.IGNORECASE,
        ),
    ),
    (
        "adult_sensitive",
        re.compile(
            r"R-?18|成人向け|性的表現|グロ表現|暴力的|政治的|宗教的|公序良俗|誹謗中傷|\bnsfw\b|\badult\s+content\b",
            re.IGNORECASE,
        ),
    ),
    (
        "attribution",
        re.compile(
            r"クレジット|自作発言|作者名(?:の)?表記|\bcredit(?:s|ing)?\b|\battribution\b|\bclaim\s+as\s+(?:your\s+)?own\b",
            re.IGNORECASE,
        ),
    ),
    (
        "permission_verb",
        re.compile(
            r"禁止|厳禁|不可|許可|してはいけません|しないでください|お断り|"
            r"(?:改変|改造|商用|再配布|利用|使用|変換|転載)可|"
            r"(?<=[\s・/／:：、,（(])可(?=[\s・/／。、,）)]|$)|"
            r"(?<![A-Za-z0-9])(?:OK|NG)(?![A-Za-z0-9])|"
            r"\bprohibited\b|\bforbidden\b|\bnot\s+allowed\b|\ballowed\b|\bpermitted\b|"
            r"\bdo\s+not\b|\bmust\s+not\b|\bno\s+(?:redistribution|commercial|editing|r-?18)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "disclaimer",
        re.compile(
            r"免責|自己責任|責任を負いません|責任を負いかねます|"
            r"\buse\s+at\s+your\s+own\s+risk\b|\bno\s+warranty\b|\bnot\s+responsible\b",
            re.IGNORECASE,
        ),
    ),
)

STANDARD_LICENSE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("license:cc_by", re.compile(r"\bCC[\s-]?BY(?:[\s-]?(?:SA|NC|ND))?(?:[\s-]?\d\.\d)?\b", re.IGNORECASE)),
    ("license:cc0", re.compile(r"\bCC0(?:\s*1\.0)?\b", re.IGNORECASE)),
    ("license:creative_commons", re.compile(r"\bCreative\s+Commons\b", re.IGNORECASE)),
    ("license:mit", re.compile(r"\bMIT\s+Licen[cs]e\b", re.IGNORECASE)),
    ("license:apache", re.compile(r"\bApache\s+Licen[cs]e\b", re.IGNORECASE)),
    ("license:bsd", re.compile(r"\bBSD\s+(?:\d-Clause\s+)?Licen[cs]e\b", re.IGNORECASE)),
    ("license:gpl", re.compile(r"\b(?:L?GPL|AGPL)(?:[\s-]?v?\d(?:\.\d)?)?\b", re.IGNORECASE)),
    ("license:mpl", re.compile(r"\bMPL[\s-]?2\.0\b", re.IGNORECASE)),
    ("license:vn3", re.compile(r"VN3\s*ライセンス|\bVN3\s+Licen[cs]e\b", re.IGNORECASE)),
    ("license:uv", re.compile(r"UV\s*ライセンス|\bUV\s+Licen[cs]e\b", re.IGNORECASE)),
    ("license:public_domain", re.compile(r"パブリックドメイン|\bPublic\s+Domain\b", re.IGNORECASE)),
    (
        "license:explicit_tag",
        re.compile(
            r"(?:ライセンス|licen[cs]e)\s*[:：]\s*(?:MIT|BSD|Apache|GPL|LGPL|MPL|CC0|CC-BY|VN3|UV)\b",
            re.IGNORECASE,
        ),
    ),
)

URL_PATTERN = re.compile(r"https?://[^\s<>'\"）)】」』]+", re.IGNORECASE)

LOCAL_README_POINTER_PATTERN = re.compile(
    r"(?:(?:同梱|添付|付属)(?:の)?\s*(?:readme|リードミー|りーどみー|テキスト|txt|ファイル)|"
    r"(?:readme|リードミー|りーどみー)(?:\.(?:txt|md))?\s*(?:を|は)?\s*(?:参照|読んで|ご覧|確認)|"
    r"\b(?:see|read|refer\s+to|check)\s+(?:the\s+)?(?:bundled\s+|included\s+)?readme\b)",
    re.IGNORECASE,
)

PLACEHOLDER_NO_TERMS_PATTERN = re.compile(
    r"(?:規約(?:は)?(?:なし|ありません|未定|後で|予定|無し)|利用規約(?:は)?(?:未定|なし|無し)|"
    r"\bno\s+terms\b|\bterms\s*[:：]?\s*(?:tbd|todo|none|n/a)\b)",
    re.IGNORECASE,
)

AMBIGUOUS_HINT_PATTERN = re.compile(
    r"(?:readme|リードミー|りーどみー|注意|お読み|必読|常識|ルール|\brule\b|\bnote\b|\bwarning\b|\bcaution\b)",
    re.IGNORECASE,
)


def classify_terms_text(
    text: str,
    *,
    is_model_name: bool = False,
) -> tuple[TextClassification, list[str]]:
    """Classify text conservatively as TERMS, AMBIGUOUS, NON_TERMS, or EMPTY.

    Does not mutate or normalize the input string returned to callers.
    """
    if not text or not text.strip():
        return TextClassification.EMPTY, []

    heading_matches = [tag for tag, pat in TERMS_HEADING_PATTERNS if pat.search(text)]
    rule_categories = [cat for cat, pat in RULE_CLAUSE_PATTERNS if pat.search(text)]
    license_matches = [tag for tag, pat in STANDARD_LICENSE_PATTERNS if pat.search(text)]
    has_url = bool(URL_PATTERN.search(text))

    signals: list[str] = []
    signals.extend(f"heading:{h}" for h in heading_matches)
    signals.extend(f"clause:{c}" for c in rule_categories)
    signals.extend(license_matches)
    if has_url:
        signals.append("url:http")

    if (
        PLACEHOLDER_NO_TERMS_PATTERN.search(text)
        and not license_matches
        and not has_url
        and len(rule_categories) < 2
    ):
        signals.append("override:placeholder_or_no_terms")
        return TextClassification.AMBIGUOUS, signals

    if (
        LOCAL_README_POINTER_PATTERN.search(text)
        and not license_matches
        and not has_url
        and len(rule_categories) < 2
    ):
        signals.append("override:local_readme_reference")
        return TextClassification.AMBIGUOUS, signals

    if license_matches:
        signals.append("rule:standard_license")
        return TextClassification.TERMS, signals

    if heading_matches and has_url:
        signals.append("rule:terms_url")
        return TextClassification.TERMS, signals

    if heading_matches and len(rule_categories) >= 1:
        signals.append("rule:heading_and_clause")
        return TextClassification.TERMS, signals

    if len(rule_categories) >= 2:
        signals.append("rule:multiple_clauses")
        return TextClassification.TERMS, signals

    if is_model_name:
        if heading_matches or rule_categories or has_url or AMBIGUOUS_HINT_PATTERN.search(text):
            signals.append("ambiguous:model_name_hint")
            return TextClassification.AMBIGUOUS, signals
        return TextClassification.NON_TERMS, []

    signals.append("ambiguous:insufficient_terms_signals")
    return TextClassification.AMBIGUOUS, signals

def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _deduplicate_paths(
    paths: Sequence[Path | str], exclude_path: Path | None = None
) -> list[Path]:
    seen: set[str] = set()
    exclude_resolved: str | None = None
    if exclude_path is not None:
        try:
            exclude_resolved = str(exclude_path.resolve()).lower()
        except OSError:
            exclude_resolved = str(exclude_path).lower()

    result: list[Path] = []
    for item in paths:
        p = Path(item)
        try:
            key = str(p.resolve()).lower()
        except OSError:
            key = str(p).lower()
        if exclude_resolved is not None and key == exclude_resolved:
            continue
        if key not in seen:
            seen.add(key)
            result.append(p)
    return result


def evaluate_pmx_terms(
    pmx_input: Path | str | Mapping[str, Any],
    bundled_files: Sequence[Path | str] | None = None,
    *,
    patterns_path: Path | str | None = None,
    auto_discover_bundled: bool = False,
) -> GateResult:
    """Evaluate conversion eligibility from a PMX file (or metadata dict) and bundled files.

    Design decision for invalid PMX input:
      Always returns Verdict.NOT_CONVERTIBLE with reason_code='pmx_unreadable'
      and detailed error grounds rather than crashing with an unhandled exception.
    """
    patterns = load_readme_patterns(patterns_path)

    pmx_path: Path | None = None
    if isinstance(pmx_input, (str, Path)):
        pmx_path = Path(pmx_input)
        try:
            metadata = parse_pmx_metadata(pmx_path)
        except PmxParseError as exc:
            return GateResult(
                verdict=Verdict.NOT_CONVERTIBLE.value,
                verdict_ja=VERDICT_JA[Verdict.NOT_CONVERTIBLE],
                source=TermsSource.NONE.value,
                reason_code="pmx_unreadable",
                grounds=[f"PMX入力を読み取れませんでした: {exc}"],
                terms_records=[],
                terms_ref={
                    "record_ids": [],
                    "saved_files": [],
                    "primary_source": TermsSource.NONE.value,
                    "has_extracted_text": False,
                },
                pmx_metadata=None,
                inspected_bundled_files=[str(Path(f)) for f in (bundled_files or [])],
                matched_readme_files=[],
            )
    elif isinstance(pmx_input, Mapping):
        try:
            metadata = parse_metadata_dict(pmx_input)
        except PmxParseError as exc:
            return GateResult(
                verdict=Verdict.NOT_CONVERTIBLE.value,
                verdict_ja=VERDICT_JA[Verdict.NOT_CONVERTIBLE],
                source=TermsSource.NONE.value,
                reason_code="pmx_unreadable",
                grounds=[f"PMXメタ情報dictが不正です: {exc}"],
                terms_records=[],
                terms_ref={
                    "record_ids": [],
                    "saved_files": [],
                    "primary_source": TermsSource.NONE.value,
                    "has_extracted_text": False,
                },
                pmx_metadata=None,
                inspected_bundled_files=[str(Path(f)) for f in (bundled_files or [])],
                matched_readme_files=[],
            )
    else:
        return GateResult(
            verdict=Verdict.NOT_CONVERTIBLE.value,
            verdict_ja=VERDICT_JA[Verdict.NOT_CONVERTIBLE],
            source=TermsSource.NONE.value,
            reason_code="pmx_unreadable",
            grounds=[f"未対応のPMX入力型です: {type(pmx_input).__name__}"],
            terms_records=[],
            terms_ref={
                "record_ids": [],
                "saved_files": [],
                "primary_source": TermsSource.NONE.value,
                "has_extracted_text": False,
            },
            pmx_metadata=None,
            inspected_bundled_files=[str(Path(f)) for f in (bundled_files or [])],
            matched_readme_files=[],
        )

    raw_bundled: list[Path | str] = []
    if bundled_files is not None:
        raw_bundled = list(bundled_files)
    elif auto_discover_bundled and pmx_path is not None and pmx_path.parent.is_dir():
        raw_bundled = sorted(p for p in pmx_path.parent.iterdir() if p.is_file())

    deduped_bundled = _deduplicate_paths(raw_bundled, exclude_path=pmx_path)
    inspected_bundled_strs = [str(p) for p in deduped_bundled]

    matched_readmes = [p for p in deduped_bundled if is_readme_filename(p, patterns)]
    matched_readme_strs = [str(p) for p in matched_readmes]

    grounds: list[str] = []
    terms_records: list[TermsRecord] = []

    readme_terms_records: list[TermsRecord] = []
    readme_ambiguous_records: list[TermsRecord] = []
    readme_undecodable_records: list[TermsRecord] = []

    for idx, rpath in enumerate(matched_readmes):
        rec_id = f"readme:{idx}"
        try:
            text, enc = read_text_file_verbatim(rpath)
        except (OSError, UnicodeDecodeError) as exc:
            rec = TermsRecord(
                id=rec_id,
                source_type=TermsSource.README.value,
                origin=str(rpath),
                encoding=None,
                classification=TextClassification.UNDECODABLE.value,
                matched_signals=["error:unreadable_or_undecodable"],
                text="",
                sha256=_sha256_text(""),
            )
            terms_records.append(rec)
            readme_undecodable_records.append(rec)
            grounds.append(
                f"同梱readme候補 '{rpath.name}' を読み取り/デコードできませんでした: {exc}"
            )
            continue

        classification, signals = classify_terms_text(text, is_model_name=False)
        rec = TermsRecord(
            id=rec_id,
            source_type=TermsSource.README.value,
            origin=str(rpath),
            encoding=enc,
            classification=classification.value,
            matched_signals=signals,
            text=text,
            sha256=_sha256_text(text),
        )
        if classification != TextClassification.EMPTY:
            terms_records.append(rec)

        if classification == TextClassification.TERMS:
            readme_terms_records.append(rec)
        elif classification == TextClassification.AMBIGUOUS:
            readme_ambiguous_records.append(rec)

    embedded_candidates: list[tuple[str, str, bool]] = [
        ("comment_jp", metadata.comment_jp, False),
        ("comment_en", metadata.comment_en, False),
        ("model_name_jp", metadata.model_name_jp, True),
        ("model_name_en", metadata.model_name_en, True),
    ]
    for extra_key, extra_val in metadata.extra_text_fields.items():
        embedded_candidates.append((extra_key, extra_val, False))

    embedded_terms_records: list[TermsRecord] = []
    embedded_ambiguous_records: list[TermsRecord] = []

    for field_name, field_text, is_name in embedded_candidates:
        classification, signals = classify_terms_text(field_text, is_model_name=is_name)
        if classification in (TextClassification.EMPTY, TextClassification.NON_TERMS):
            continue
        rec = TermsRecord(
            id=f"embedded:{field_name}",
            source_type=TermsSource.EMBEDDED.value,
            origin=field_name,
            encoding=metadata.encoding,
            classification=classification.value,
            matched_signals=signals,
            text=field_text,
            sha256=_sha256_text(field_text),
        )
        terms_records.append(rec)
        if classification == TextClassification.TERMS:
            embedded_terms_records.append(rec)
        elif classification == TextClassification.AMBIGUOUS:
            embedded_ambiguous_records.append(rec)

    if readme_terms_records:
        verdict = Verdict.CONVERTIBLE
        source = TermsSource.README
        reason_code = "readme_terms_found"
        primary_records = readme_terms_records
        names = ", ".join(Path(r.origin).name for r in readme_terms_records)
        grounds.append(f"同梱readme ({names}) に規約と判定できる記述を確認しました。")
    elif embedded_terms_records:
        verdict = Verdict.CONVERTIBLE
        source = TermsSource.EMBEDDED
        reason_code = "embedded_terms_found"
        primary_records = embedded_terms_records
        fields = ", ".join(r.origin for r in embedded_terms_records)
        if matched_readmes:
            grounds.append(
                "同梱readmeに明確な規約記述はありませんでしたが、PMX内埋め込みテキストに規約の出所を確認しました。"
            )
        grounds.append(f"PMX埋め込み欄 ({fields}) に規約の出所として読める記述を確認しました。")
    elif readme_ambiguous_records or readme_undecodable_records or embedded_ambiguous_records:
        verdict = Verdict.NEEDS_CONFIRMATION
        if readme_ambiguous_records or readme_undecodable_records:
            source = TermsSource.README
            reason_code = (
                "ambiguous_readme_text"
                if readme_ambiguous_records
                else "readme_undecodable"
            )
            primary_records = (
                readme_ambiguous_records + readme_undecodable_records + embedded_ambiguous_records
            )
        else:
            source = TermsSource.EMBEDDED
            reason_code = "ambiguous_embedded_text"
            primary_records = embedded_ambiguous_records
        if readme_ambiguous_records:
            names = ", ".join(Path(r.origin).name for r in readme_ambiguous_records)
            grounds.append(
                f"同梱readme ({names}) にテキストが存在しますが、利用規約かどうか機械判定できないため要確認としました。"
            )
        if embedded_ambiguous_records:
            fields = ", ".join(r.origin for r in embedded_ambiguous_records)
            grounds.append(
                f"PMX埋め込み欄 ({fields}) にテキストが存在しますが、規約の出所として明確でないため要確認としました。"
            )
    else:
        verdict = Verdict.NOT_CONVERTIBLE
        source = TermsSource.NONE
        reason_code = "no_terms_source"
        primary_records = []
        if matched_readmes:
            grounds.append(
                "同梱readme候補は存在しましたが空であり、PMX内埋め込み規約も確認できませんでした。"
            )
        else:
            grounds.append("同梱readmeおよびPMX内の埋め込み規約のいずれも確認できませんでした。")

    terms_ref = {
        "record_ids": [r.id for r in primary_records],
        "saved_files": [],
        "primary_source": source.value,
        "has_extracted_text": any(bool(r.text) for r in terms_records),
    }

    return GateResult(
        verdict=verdict.value,
        verdict_ja=VERDICT_JA[verdict],
        source=source.value,
        reason_code=reason_code,
        grounds=grounds,
        terms_records=terms_records,
        terms_ref=terms_ref,
        pmx_metadata=metadata.to_dict(),
        inspected_bundled_files=inspected_bundled_strs,
        matched_readme_files=matched_readme_strs,
    )


def _safe_filename_component(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", raw).strip("._")
    return cleaned or "terms"


def save_gate_result(result: GateResult, output_dir: Path | str) -> Path:
    """Save judgement.json and verbatim extracted terms text files into output_dir.

    Original extracted text is written without any modification (exact newlines
    and characters preserved). Never touches input files.
    """
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    saved_files: list[str] = []
    for idx, rec in enumerate(result.terms_records, start=1):
        if not rec.text:
            continue
        origin_label = (
            Path(rec.origin).name
            if rec.source_type == TermsSource.README.value
            else rec.origin
        )
        safe_label = _safe_filename_component(origin_label)
        txt_filename = f"terms_{idx:02d}_{rec.source_type}_{safe_label}.txt"
        txt_path = out_dir / txt_filename
        with txt_path.open("w", encoding="utf-8", newline="") as fh:
            fh.write(rec.text)
        rec.saved_path = str(txt_path)
        saved_files.append(str(txt_path))

    result.terms_ref["saved_files"] = saved_files

    judgement_path = out_dir / "judgement.json"
    with judgement_path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(result.to_json(indent=2) + "\n")

    return judgement_path


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pmx_terms_gate",
        description="PMX terms gatekeeper: check conversion eligibility from bundled readme or embedded PMX text.",
    )
    input_group = parser.add_mutually_exclusive_group(required=True)
    input_group.add_argument(
        "pmx",
        nargs="?",
        help="Path to the target .pmx file.",
    )
    input_group.add_argument(
        "--metadata-json",
        dest="metadata_json",
        help="Path to a JSON file containing extracted PMX metadata dict.",
    )
    parser.add_argument(
        "--bundled",
        nargs="*",
        default=None,
        help="Explicit list of bundled files to inspect.",
    )
    parser.add_argument(
        "--bundled-dir",
        dest="bundled_dir",
        default=None,
        help="Directory whose files should be inspected as bundled files.",
    )
    parser.add_argument(
        "--no-discover",
        action="store_true",
        help="Disable automatic sibling file discovery when --bundled/--bundled-dir are omitted.",
    )
    parser.add_argument(
        "--patterns",
        default=None,
        help="Path to external readme filename patterns JSON (default: readme_patterns.json).",
    )
    parser.add_argument(
        "--output-dir",
        dest="output_dir",
        default=None,
        help="Directory to save judgement.json and verbatim extracted terms text files.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    pmx_input: Path | Mapping[str, Any]
    if args.metadata_json is not None:
        meta_path = Path(args.metadata_json)
        try:
            with meta_path.open("r", encoding="utf-8") as fh:
                pmx_input = json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            print(f"Error reading --metadata-json: {exc}", file=sys.stderr)
            return 2
    else:
        pmx_input = Path(args.pmx)

    bundled_list: list[Path] | None = None
    if args.bundled is not None or args.bundled_dir is not None:
        bundled_list = []
        if args.bundled is not None:
            bundled_list.extend(Path(p) for p in args.bundled)
        if args.bundled_dir is not None:
            bdir = Path(args.bundled_dir)
            if not bdir.is_dir():
                print(f"Error: --bundled-dir is not a directory: {bdir}", file=sys.stderr)
                return 2
            bundled_list.extend(sorted(p for p in bdir.iterdir() if p.is_file()))

    auto_discover = (bundled_list is None) and (not args.no_discover)

    try:
        result = evaluate_pmx_terms(
            pmx_input,
            bundled_files=bundled_list,
            patterns_path=args.patterns,
            auto_discover_bundled=auto_discover,
        )
    except (OSError, ValueError) as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    if args.output_dir is not None:
        save_gate_result(result, args.output_dir)

    print(result.to_json(indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
