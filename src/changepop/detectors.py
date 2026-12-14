"""Declarative YAML AI-signal detector engine (zero code execution)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

REQUIRED_DETECTOR_KEYS = {"id", "pattern", "confidence", "source"}
ALLOWED_CONFIDENCE_VALUES = {"high", "medium", "low"}
ALLOWED_PATTERN_TYPES = {
    "commit_trailer",
    "bot_author",
    "branch_prefix",
    "git_notes",
    "changed_path",
}


@dataclass(frozen=True)
class DetectorDefinition:
    """Validated declarative AI signal detector loaded from YAML."""

    id: str
    pattern_type: str
    pattern: dict[str, Any]
    confidence: str
    source: str
    source_path: str = ""


@dataclass(frozen=True)
class DetectorMatch:
    """Single matched AI detector with its specific evidence string."""

    detector_id: str
    evidence: str
    confidence: str

    def format_entry(self) -> str:
        """Format as '<detector_id>, <confidence> confidence: <evidence>'."""
        return f"{self.detector_id}, {self.confidence} confidence: {self.evidence}"


@dataclass
class ChangeSignalContext:
    """Read-only GitHub evidence inspected by AI detectors for a single change."""

    author: str = ""
    branch_ref: str = ""
    pr_body: str = ""
    commits: list[dict[str, Any]] = field(default_factory=list)
    changed_files: list[str] = field(default_factory=list)
    git_notes_by_ref: dict[str, dict[str, str]] = field(default_factory=dict)


def _validate_pattern(pattern_obj: Any, source: str) -> str:
    if not isinstance(pattern_obj, dict) or not pattern_obj:
        raise ValueError(f"Detector {source}: 'pattern' must be a non-empty mapping.")

    p_type = str(pattern_obj.get("type") or "").strip()
    if p_type not in ALLOWED_PATTERN_TYPES:
        raise ValueError(
            f"Detector {source}: unsupported pattern.type {p_type!r}. "
            f"Allowed types: {', '.join(sorted(ALLOWED_PATTERN_TYPES))}"
        )

    if p_type == "commit_trailer":
        regex_str = str(pattern_obj.get("regex") or "").strip()
        if not regex_str:
            raise ValueError(
                f"Detector {source}: commit_trailer pattern requires a non-empty 'regex'."
            )
        try:
            re.compile(regex_str)
        except re.error as exc:
            raise ValueError(
                f"Detector {source}: invalid regex {regex_str!r}: {exc}"
            ) from exc

    elif p_type == "bot_author":
        authors = pattern_obj.get("authors")
        if not isinstance(authors, list) or not authors or not all(
            str(a).strip() for a in authors
        ):
            raise ValueError(
                f"Detector {source}: bot_author pattern requires a non-empty 'authors' list."
            )

    elif p_type == "branch_prefix":
        prefixes = pattern_obj.get("prefixes")
        if not isinstance(prefixes, list) or not prefixes or not all(
            str(p).strip() for p in prefixes
        ):
            raise ValueError(
                f"Detector {source}: branch_prefix pattern requires a non-empty 'prefixes' list."
            )

    elif p_type == "git_notes":
        ref = str(pattern_obj.get("ref") or "").strip()
        if not ref:
            raise ValueError(
                f"Detector {source}: git_notes pattern requires a non-empty 'ref'."
            )

    elif p_type == "changed_path":
        path_prefix = str(pattern_obj.get("path_prefix") or "").strip()
        if not path_prefix:
            raise ValueError(
                f"Detector {source}: changed_path pattern requires a non-empty 'path_prefix'."
            )

    return p_type


def parse_detector_yaml(data: Any, source_path: str = "<memory>") -> DetectorDefinition:
    """Validate a parsed YAML mapping and return a DetectorDefinition."""
    if not isinstance(data, dict):
        raise ValueError(f"Detector {source_path} must be a YAML mapping.")

    missing = REQUIRED_DETECTOR_KEYS - set(data.keys())
    if missing:
        raise ValueError(
            f"Detector {source_path} is missing required field(s): {', '.join(sorted(missing))}"
        )

    extra = set(data.keys()) - REQUIRED_DETECTOR_KEYS
    if extra:
        raise ValueError(
            f"Detector {source_path} has unknown field(s): {', '.join(sorted(extra))}"
        )

    det_id = str(data["id"] or "").strip()
    confidence = str(data["confidence"] or "").strip().lower()
    source_ref = str(data["source"] or "").strip()

    if not det_id or not source_ref:
        raise ValueError(
            f"Detector {source_path}: 'id' and 'source' must be non-empty strings."
        )

    if confidence not in ALLOWED_CONFIDENCE_VALUES:
        raise ValueError(
            f"Detector {source_path}: invalid confidence {confidence!r}. "
            f"Allowed values: {', '.join(sorted(ALLOWED_CONFIDENCE_VALUES))}"
        )

    pattern_obj = data["pattern"]
    p_type = _validate_pattern(pattern_obj, source_path)

    return DetectorDefinition(
        id=det_id,
        pattern_type=p_type,
        pattern=pattern_obj,
        confidence=confidence,
        source=source_ref,
        source_path=source_path,
    )


def default_detectors_dir() -> Path:
    """Locate the default detectors/ai directory relative to CWD or package root."""
    cwd_det = Path("detectors") / "ai"
    if cwd_det.is_dir():
        return cwd_det
    pkg_det = Path(__file__).resolve().parent / "detectors" / "ai"
    if pkg_det.is_dir():
        return pkg_det
    repo_root_det = Path(__file__).resolve().parent.parent.parent / "detectors" / "ai"
    return repo_root_det


def load_detectors(detectors_dir: Path | None = None) -> list[DetectorDefinition]:
    """Load and validate all *.yaml detector files from detectors_dir, sorted by id."""
    target_dir = detectors_dir if detectors_dir is not None else default_detectors_dir()
    if not target_dir.is_dir():
        raise ValueError(f"Detectors directory not found: {target_dir}")

    yaml_files = sorted(
        list(target_dir.glob("*.yaml")) + list(target_dir.glob("*.yml"))
    )
    if not yaml_files:
        raise ValueError(f"No detector YAML files found in {target_dir}")

    detectors: list[DetectorDefinition] = []
    seen_ids: set[str] = set()
    for file_path in yaml_files:
        raw = yaml.safe_load(file_path.read_text(encoding="utf-8"))
        det = parse_detector_yaml(raw, source_path=str(file_path))
        if det.id in seen_ids:
            raise ValueError(f"Duplicate detector id {det.id!r} in {file_path}")
        seen_ids.add(det.id)
        detectors.append(det)

    detectors.sort(key=lambda d: d.id)
    return detectors


def _match_single_detector(
    detector: DetectorDefinition, ctx: ChangeSignalContext
) -> DetectorMatch | None:
    p_type = detector.pattern_type
    pat = detector.pattern

    if p_type == "bot_author":
        target_authors = {
            str(a).strip().lower(): str(a).strip() for a in pat["authors"]
        }
        pr_author_lower = (ctx.author or "").strip().lower()
        if pr_author_lower in target_authors:
            return DetectorMatch(
                detector_id=detector.id,
                evidence=f"author={ctx.author}",
                confidence=detector.confidence,
            )
        for commit_item in ctx.commits:
            c_login = ((commit_item.get("author") or {}).get("login") or "").strip()
            c_name = (
                ((commit_item.get("commit") or {}).get("author") or {}).get("name")
                or ""
            ).strip()
            for candidate in (c_login, c_name):
                if candidate and candidate.lower() in target_authors:
                    c_sha = (commit_item.get("sha") or "")[:12]
                    return DetectorMatch(
                        detector_id=detector.id,
                        evidence=f"commit={c_sha} author={candidate}",
                        confidence=detector.confidence,
                    )

    elif p_type == "branch_prefix":
        branch = (ctx.branch_ref or "").strip()
        if branch:
            branch_lower = branch.lower()
            for prefix in pat["prefixes"]:
                pref_str = str(prefix).strip()
                if branch_lower.startswith(pref_str.lower()):
                    return DetectorMatch(
                        detector_id=detector.id,
                        evidence=f"branch={branch}",
                        confidence=detector.confidence,
                    )

    elif p_type == "commit_trailer":
        compiled = re.compile(str(pat["regex"]))
        for commit_item in ctx.commits:
            msg = ((commit_item.get("commit") or {}).get("message") or "").strip()
            if not msg:
                continue
            m = compiled.search(msg)
            if m:
                matched_line = m.group(0).strip()
                c_sha = (commit_item.get("sha") or "")[:12]
                evidence_str = (
                    f"commit={c_sha} trailer='{matched_line}'"
                    if c_sha
                    else f"trailer='{matched_line}'"
                )
                return DetectorMatch(
                    detector_id=detector.id,
                    evidence=evidence_str,
                    confidence=detector.confidence,
                )

    elif p_type == "git_notes":
        ref_name = str(pat["ref"]).strip()
        notes_map = ctx.git_notes_by_ref.get(ref_name) or {}
        if notes_map:
            for commit_item in ctx.commits:
                full_sha = (commit_item.get("sha") or "").strip()
                if full_sha and full_sha in notes_map:
                    note_blob = notes_map[full_sha][:12]
                    return DetectorMatch(
                        detector_id=detector.id,
                        evidence=f"ref={ref_name} commit={full_sha[:12]} note_blob={note_blob}",
                        confidence=detector.confidence,
                    )

    elif p_type == "changed_path":
        prefix = str(pat["path_prefix"]).strip()
        for file_path in ctx.changed_files:
            norm_path = file_path.lstrip("/")
            if norm_path.startswith(prefix):
                return DetectorMatch(
                    detector_id=detector.id,
                    evidence=f"path={norm_path}",
                    confidence=detector.confidence,
                )

    return None


def evaluate_ai_detectors(
    detectors: list[DetectorDefinition],
    ctx: ChangeSignalContext,
) -> tuple[str, str, str]:
    """Evaluate all AI detectors against a ChangeSignalContext.

    Returns:
      (ai_assisted_flag, ai_evidence, ai_assisted_column)
      - ai_assisted_flag is strictly 'yes' or 'unknown' (never 'no' or 'human').
      - ai_evidence is semicolon-separated '<detector_id>, <confidence> confidence: <evidence>' or ''.
      - ai_assisted_column is 'yes (<ai_evidence>)' when matched, else 'unknown'.
    """
    matches: list[DetectorMatch] = []
    for det in detectors:
        match = _match_single_detector(det, ctx)
        if match is not None:
            matches.append(match)

    if not matches:
        return "unknown", "", "unknown"

    evidence_str = "; ".join(m.format_entry() for m in matches)
    column_str = f"yes ({evidence_str})"
    return "yes", evidence_str, column_str
