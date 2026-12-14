"""Exporters for CSVs, XLSX auditor workbook, completeness records, run log, and SHA-256 manifests."""

from __future__ import annotations

import csv
import hashlib
import json
import platform
import random
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Any, Sequence
from xml.sax.saxutils import escape as xml_escape

import yaml

from changepop import APP_NAME, __version__
from changepop.models import (
    CHECK_RUNS_NOT_READABLE_STATUS,
    COMPLETENESS_CSV_COLUMNS,
    EXCEPTIONS_CSV_COLUMNS,
    LANDING_SOURCE_ACTIVITY,
    LANDING_SOURCE_FALLBACK,
    METHODOLOGY_CSV_COLUMNS,
    POPULATION_CSV_COLUMNS,
    RUN_LOG_CSV_COLUMNS,
    SAMPLE_CSV_COLUMNS,
    CompletenessReport,
    ExceptionRow,
    ManifestData,
    MethodologyRow,
    PopulationRow,
    RunLog,
)

from changepop.rules import rule_referenced_fields

if TYPE_CHECKING:
    from changepop.detectors import DetectorDefinition
    from changepop.policy import PolicyConfig
    from changepop.rules import RuleDefinition

_ILLEGAL_XML_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_FIXED_ZIP_DATETIME = (1980, 1, 1, 0, 0, 0)
_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"

EVIDENCE_MANIFEST = "manifest.json"
RUN_MANIFEST = "run_manifest.json"
RUN_LOG_JSON = "run_log.json"
RUN_LOG_CSV = "run_log.csv"

# Characters that make spreadsheet software treat a CSV cell as a formula.
_FORMULA_TRIGGERS = ("=", "+", "-", "@", "\t", "\r")


def csv_safe(value: Any) -> Any:
    """Prefix text that a spreadsheet would run as a formula with an apostrophe.

    PR titles and commit messages are written by anyone who can open a pull request, and an
    auditor opening population.csv in Excel must never execute them. The XLSX is not affected:
    it stores every cell as an inline string, which spreadsheets never evaluate.
    """
    if isinstance(value, str) and value.startswith(_FORMULA_TRIGGERS):
        return "'" + value
    return value


def validate_sample_args(sample_size: int | None, seed: str | None) -> None:
    """Validate that --sample-size and --seed are provided together and are valid."""
    if (sample_size is None) != (seed is None):
        raise ValueError(
            "Both --sample-size and --seed must be provided together to generate a sample."
        )
    if sample_size is not None:
        if sample_size < 1:
            raise ValueError("--sample-size must be a positive integer (>= 1).")
        if seed is None or not str(seed).strip():
            raise ValueError("--seed must be a non-empty string.")


def select_population_sample(
    rows: Sequence[PopulationRow],
    sample_size: int,
    seed: str,
) -> list[PopulationRow]:
    """Select a deterministic simple random sample of population rows using SHA-256 seeded PRNG."""
    validate_sample_args(sample_size, seed)
    if sample_size > len(rows):
        raise ValueError(
            f"--sample-size ({sample_size}) cannot exceed population size ({len(rows)})."
        )
    seed_bytes = hashlib.sha256(str(seed).encode("utf-8")).digest()
    seed_int = int.from_bytes(seed_bytes, "big")
    rng = random.Random(seed_int)
    return rng.sample(list(rows), sample_size)


def _landing_source_phrase(completeness: CompletenessReport) -> str:
    sources = set(completeness.landing_time_source.values())
    if sources == {LANDING_SOURCE_ACTIVITY}:
        return "GitHub's repository activity log for the default branch (exact landing times)"
    if sources == {LANDING_SOURCE_FALLBACK}:
        return (
            "the default branch's first-parent commit history, using committer dates as landing times "
            "(the repository activity log did not cover the window)"
        )
    if sources:
        return "GitHub's repository activity log where it covers the window, otherwise first-parent commit history (see Completeness, landing_time_source)"
    return "no direct-push reconciliation (disabled)"


def build_methodology_rows(
    completeness: CompletenessReport,
    policy: PolicyConfig | None = None,
    rules: Sequence[RuleDefinition] | None = None,
    detectors: Sequence[DetectorDefinition] | None = None,
    sample_size: int | None = None,
    seed: str | None = None,
) -> list[MethodologyRow]:
    """Build deterministic PBC-ready Methodology rows. Only facts about the window appear here."""
    rule_ids = [r.id for r in rules] if rules else []
    detector_ids = [d.id for d in detectors] if detectors else []
    counts = completeness.counts
    latest_commit_rule = bool(policy.require_approval_on_latest_commit) if policy else False

    if sample_size is not None and seed is not None:
        sampling_summary = (
            f"A simple random sample of {sample_size} change(s) was selected from the "
            f"{counts.population_count} population item(s) using deterministic "
            f"PRNG seed '{seed}' (--sample-size {sample_size} --seed {seed})."
        )
    else:
        sampling_summary = (
            "No sample was selected by the tool (--sample-size and --seed were not passed). "
            "Sample selection belongs to the auditor."
        )

    approvals_text = (
        "A pull request counts as approved when a reviewer other than its author approved it before it was merged. "
        "For each reviewer, their latest approve or request-changes review submitted before the merge decides; "
        "a review submitted after the merge never removes an earlier approval. Dismissed approvals never count. "
        "Approvals given before later commits were pushed to the pull request still count by default. "
        "To count only approvals of the final commit, set require_approval_on_latest_commit: true in policy.yaml "
        f"(this run used require_approval_on_latest_commit: {'true' if latest_commit_rule else 'false'}). "
        "When policy.yaml lists allowed_approvers, only those people and members of those teams count. "
        "Approvals submitted after the merge but within the window are listed with '(after merge)' and flagged by the "
        "approved_after_merge rule."
    )

    unreadable_checks = counts.check_runs_not_readable_count
    rules_reading_checks = sorted(
        r.id for r in (rules or []) if "final_check_status" in rule_referenced_fields(r)
    )
    check_rules_impact = (
        f"Exception rule(s) {', '.join(rules_reading_checks)} read final_check_status, so for a change whose check "
        "runs the token could not read, their result cannot be relied on. "
        if rules_reading_checks
        else "No built-in exception rule reads final_check_status, so the population and exceptions are unaffected. "
    )
    check_status_text = (
        "final_check_status combines the check runs and commit statuses on the change's commit as of the window end: "
        "FAILURE if any failed, otherwise PENDING if any had not finished, otherwise SUCCESS if any passed, NEUTRAL if "
        "all were neutral or skipped, and NONE if the commit had none. Re-runs supersede earlier results. "
        "When the token is not allowed to read a change's check runs (fine-grained personal access tokens cannot read "
        "them on private repositories), the run continues: commit statuses are still read, final_check_status is "
        f"FAILURE if one of them had failed by the window end, and otherwise '{CHECK_RUNS_NOT_READABLE_STATUS}'. "
        + check_rules_impact
        + (
            f"In this package, {unreadable_checks} change(s) had check runs the token could not read "
            f"({', '.join(f'{repo}: {n}' for repo, n in sorted(completeness.check_runs_not_readable.items()))})."
            if unreadable_checks
            else "In this package, the token could read the check runs of every change."
        )
    )
    unreadable_checks_sentence = (
        f"For {unreadable_checks} change(s) the token could not read check runs, so their final_check_status is "
        f"'{CHECK_RUNS_NOT_READABLE_STATUS}' unless a commit status had failed (see check_status). "
        if unreadable_checks
        else ""
    )

    pbc_narrative = (
        f"This change-management population for repository '{completeness.repository}' "
        f"(default branch '{completeness.default_branch}') covers changes that landed on the default branch from "
        f"{completeness.window_from} ({completeness.window_start_utc}) through "
        f"{completeness.window_to} ({completeness.window_end_utc}). It was generated with "
        f"{completeness.tool_name} v{completeness.tool_version} using only read-only HTTP GET requests to "
        f"https://api.github.com. It contains {counts.population_count} change(s): "
        f"{counts.merged_pr_count} pull request(s) merged into the default branch within the window, and "
        f"{counts.direct_push_count} direct push(es), meaning changes that landed on the default branch without a "
        f"pull request. Landings were taken from {_landing_source_phrase(completeness)}: "
        f"{counts.landings_in_window} landing(s) in the window, {counts.landings_reconciled_to_prs} of them pull "
        f"request merges, {counts.force_pushes_in_window} of them force pushes. "
        f"{approvals_text} "
        f"{unreadable_checks_sentence}"
        f"Each change was evaluated deterministically against declarative YAML exception rules "
        f"({', '.join(rule_ids) or 'none'}) and AI-assistance detectors ({', '.join(detector_ids) or 'none'}), "
        f"identifying {counts.ai_assisted_count} AI-assisted change(s) and {counts.exception_count} exception flag(s). "
        f"{sampling_summary} "
        f"Output file integrity is verifiable via the SHA-256 hashes recorded in manifest.json. "
        f"The API call log and any activity after the window for this particular run are in run_log.json, "
        f"which is expected to differ between runs."
    )

    policy_desc = (
        f"default_branch_override={bool(policy.default_branch) if policy else False}, "
        f"allowed_approvers_restricted={policy.has_approver_restriction() if policy else False}, "
        f"require_approval_on_latest_commit={latest_commit_rule}, "
        f"emergency_label='{policy.emergency_label if policy else 'emergency'}', "
        f"ticket_pattern='{policy.ticket_pattern if policy else ''}'"
    )

    limits_text = " ".join(lim["description"] for lim in completeness.limits)

    return [
        MethodologyRow(
            section="pbc_response",
            title="PBC Response Narrative (Copy-Paste Ready)",
            content=pbc_narrative,
        ),
        MethodologyRow(
            section="tool_and_version",
            title="Tool and Version",
            content=(
                f"{completeness.tool_name} v{completeness.tool_version} (deterministic local CLI; read-only GitHub "
                "REST API client). The Python version and the SHA-256 of every rule and detector file used are "
                "recorded in manifest.json."
            ),
        ),
        MethodologyRow(
            section="scope_and_window",
            title="Repository Scope and Audit Window",
            content=(
                f"Repository: {completeness.repository} | Default branch: {completeness.default_branch} | "
                f"Window: {completeness.window_from} ({completeness.window_start_utc}) to "
                f"{completeness.window_to} ({completeness.window_end_utc})."
            ),
        ),
        MethodologyRow(
            section="query_and_reconciliation",
            title="What Was Queried and How",
            content=(
                "Read-only HTTP GET requests to https://api.github.com: "
                "(1) GET /repos/{owner}/{repo} for repository metadata and default branch; "
                "(2) GET /repos/{owner}/{repo}/git/ref/notes/ai (plus /git/commits and /git/trees when present) for git-ai provenance notes; "
                "(3) paginated GET /repos/{owner}/{repo}/pulls?state=closed&base={default_branch}&sort=updated&direction=desc, keeping pull requests whose merged_at falls in the UTC window; "
                "(4) per pull request GET /pulls/{number}, /pulls/{number}/commits, /pulls/{number}/files, /pulls/{number}/reviews, /commits/{head_sha}/check-runs?filter=all and /commits/{head_sha}/statuses; "
                "(5) GET /repos/{owner}/{repo}/activity?ref=refs/heads/{default_branch} to list every change that landed on the default branch, with its landing time and actor (falling back to GET /repos/{owner}/{repo}/commits?sha={default_branch}&since={start} and a first-parent walk where the activity log does not cover the window); "
                "(6) for each landing that is not a pull request merge, GET /commits/{sha}/pulls to confirm no merged pull request into the default branch produced it, then GET /compare/{before}...{after}, /commits/{sha}/check-runs?filter=all and /commits/{sha}/statuses."
            ),
        ),
        MethodologyRow(
            section="approvals",
            title="How Approvals Are Judged",
            content=approvals_text,
        ),
        MethodologyRow(
            section="check_status",
            title="How the Final Check Status Is Judged",
            content=check_status_text,
        ),
        MethodologyRow(
            section="policy_rules_and_ai_detection",
            title="Policy, Exception Rules, and AI-Assistance Detection",
            content=(
                f"Policy configuration: {policy_desc}. "
                f"Exception rules evaluated ({len(rule_ids)}): {', '.join(rule_ids) or 'none'}. "
                f"AI detectors evaluated ({len(detector_ids)}): {', '.join(detector_ids) or 'none'}. "
                "The ai_assisted column reports 'yes (<detector_id>, <confidence> confidence: <evidence>)' when "
                "observable evidence matches, with one entry per matching detector, or 'unknown' when no signal is "
                "present (never 'no' or 'human'). The SHA-256 of each detector file used is in manifest.json."
            ),
        ),
        MethodologyRow(
            section="sampling",
            title="Sampling Procedure",
            content=sampling_summary,
        ),
        MethodologyRow(
            section="completeness_limits",
            title="Completeness Boundaries and Known Limits",
            content=limits_text,
        ),
        MethodologyRow(
            section="csv_formula_protection",
            title="CSV Formula Protection",
            content=(
                "In the CSV files, any cell that begins with =, +, -, @, a tab or a carriage return is prefixed with an "
                "apostrophe (') so spreadsheet software shows it as text instead of running it as a formula. "
                "changepop.xlsx stores every cell as plain text and is not altered."
            ),
        ),
        MethodologyRow(
            section="integrity_verification",
            title="Output Integrity Verification",
            content=(
                "manifest.json records the SHA-256 hash of every evidence file, the tool and Python versions, the "
                "exact parameters, and the SHA-256 of every rule, detector and policy file used. Re-running the same "
                "command over the same closed window reproduces those files byte for byte. run_manifest.json records "
                "the SHA-256 of the run log, which differs from run to run. Run `changepop verify` to recompute and "
                "check every hash."
            ),
        ),
    ]


def _write_csv(columns: Sequence[str], dict_rows: Sequence[dict[str, Any]], output_path: Path) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(columns), lineterminator="\n")
        writer.writeheader()
        for row in dict_rows:
            writer.writerow({k: csv_safe(v) for k, v in row.items()})
    return output_path


def write_population_csv(rows: Sequence[PopulationRow], output_path: Path) -> Path:
    """Write population rows to a deterministic UTF-8 CSV file."""
    return _write_csv(POPULATION_CSV_COLUMNS, [r.to_csv_dict() for r in rows], output_path)


def write_exceptions_csv(rows: Sequence[ExceptionRow], output_path: Path) -> Path:
    """Write exception rows (with rendered explain text) to a deterministic UTF-8 CSV file."""
    return _write_csv(EXCEPTIONS_CSV_COLUMNS, [r.to_csv_dict() for r in rows], output_path)


def write_completeness_csv(report: CompletenessReport, output_path: Path) -> Path:
    """Write completeness scope, filters, window counts and limits to a deterministic UTF-8 CSV file."""
    return _write_csv(COMPLETENESS_CSV_COLUMNS, report.to_csv_rows(), output_path)


def write_sample_csv(rows: Sequence[PopulationRow], output_path: Path) -> Path:
    """Write sampled population rows to a deterministic UTF-8 CSV file."""
    return _write_csv(SAMPLE_CSV_COLUMNS, [r.to_csv_dict() for r in rows], output_path)


def write_methodology_csv(rows: Sequence[MethodologyRow], output_path: Path) -> Path:
    """Write methodology rows to a deterministic UTF-8 CSV file."""
    return _write_csv(METHODOLOGY_CSV_COLUMNS, [r.to_csv_dict() for r in rows], output_path)


def write_run_log_csv(run_log: RunLog, output_path: Path) -> Path:
    """Write the run-dependent log (API calls, paging counts, post-window activity) to CSV."""
    return _write_csv(RUN_LOG_CSV_COLUMNS, run_log.to_csv_rows(), output_path)


def _write_json(payload: Any, output_path: Path) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(payload, indent=2, sort_keys=False) + "\n", encoding="utf-8", newline="\n")
    return output_path


def write_completeness_json(report: CompletenessReport, output_path: Path) -> Path:
    """Write the completeness report (window facts, filters, counts, limits) to deterministic JSON."""
    return _write_json(report.to_dict(), output_path)


def write_run_log_json(run_log: RunLog, output_path: Path) -> Path:
    """Write the run-dependent log to JSON."""
    return _write_json(run_log.to_dict(), output_path)


def _col_letter(col_idx_1based: int) -> str:
    """Convert 1-based column index to Excel column letters (1 -> A, 26 -> Z, 27 -> AA)."""
    letters: list[str] = []
    n = col_idx_1based
    while n > 0:
        n, rem = divmod(n - 1, 26)
        letters.append(chr(ord("A") + rem))
    return "".join(reversed(letters))


def _sanitize_xml_text(value: Any) -> str:
    if value is None:
        return ""
    raw = str(value)
    cleaned = _ILLEGAL_XML_CHARS_RE.sub("", raw)
    return xml_escape(cleaned, {'"': "&quot;", "'": "&apos;"})


def _build_worksheet_xml(
    headers: Sequence[str],
    data_rows: Sequence[Sequence[Any]],
) -> bytes:
    """Build deterministic OpenXML worksheet bytes with inlineStr cells matching CSV text."""
    all_rows: list[Sequence[Any]] = [list(headers), *data_rows]
    num_cols = max(len(headers), 1)
    num_rows = len(all_rows)
    last_cell_ref = f"{_col_letter(num_cols)}{num_rows}"

    lines: list[str] = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        f'<worksheet xmlns="{_MAIN_NS}">',
        f'  <dimension ref="A1:{last_cell_ref}"/>',
        "  <sheetViews>",
        '    <sheetView workbookViewId="0"/>',
        "  </sheetViews>",
        '  <sheetFormatPr defaultRowHeight="15"/>',
        "  <sheetData>",
    ]

    for r_idx, row_values in enumerate(all_rows, start=1):
        style_attr = ' s="1"' if r_idx == 1 else ""
        lines.append(f'    <row r="{r_idx}">')
        for c_idx, val in enumerate(row_values, start=1):
            cell_ref = f"{_col_letter(c_idx)}{r_idx}"
            escaped = _sanitize_xml_text(val)
            lines.append(
                f'      <c r="{cell_ref}" t="inlineStr"{style_attr}><is><t xml:space="preserve">{escaped}</t></is></c>'
            )
        lines.append("    </row>")

    lines.extend(
        [
            "  </sheetData>",
            "</worksheet>",
        ]
    )
    return ("\n".join(lines) + "\n").encode("utf-8")


def _build_content_types_xml(sheet_count: int) -> bytes:
    overrides = [
        '  <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
        '  <Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>',
    ]
    for idx in range(1, sheet_count + 1):
        overrides.append(
            f'  <Override PartName="/xl/worksheets/sheet{idx}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        )
    xml_str = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">\n'
        '  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>\n'
        '  <Default Extension="xml" ContentType="application/xml"/>\n'
        + "\n".join(overrides)
        + "\n</Types>\n"
    )
    return xml_str.encode("utf-8")


def _build_root_rels_xml() -> bytes:
    xml_str = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<Relationships xmlns="{_PKG_REL_NS}">\n'
        '  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>\n'
        "</Relationships>\n"
    )
    return xml_str.encode("utf-8")


def _build_workbook_xml(sheet_names: Sequence[str]) -> bytes:
    sheet_entries: list[str] = []
    for idx, name in enumerate(sheet_names, start=1):
        escaped_name = _sanitize_xml_text(name)
        sheet_entries.append(
            f'    <sheet name="{escaped_name}" sheetId="{idx}" r:id="rId{idx}"/>'
        )
    xml_str = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<workbook xmlns="{_MAIN_NS}" xmlns:r="{_REL_NS}">\n'
        "  <sheets>\n"
        + "\n".join(sheet_entries)
        + "\n  </sheets>\n"
        "</workbook>\n"
    )
    return xml_str.encode("utf-8")


def _build_workbook_rels_xml(sheet_count: int) -> bytes:
    rels: list[str] = []
    for idx in range(1, sheet_count + 1):
        rels.append(
            f'  <Relationship Id="rId{idx}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{idx}.xml"/>'
        )
    style_rid = sheet_count + 1
    rels.append(
        f'  <Relationship Id="rId{style_rid}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
    )
    xml_str = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<Relationships xmlns="{_PKG_REL_NS}">\n'
        + "\n".join(rels)
        + "\n</Relationships>\n"
    )
    return xml_str.encode("utf-8")


def _build_styles_xml() -> bytes:
    xml_str = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<styleSheet xmlns="{_MAIN_NS}">\n'
        '  <fonts count="2">\n'
        '    <font><sz val="11"/><name val="Calibri"/></font>\n'
        '    <font><b/><sz val="11"/><name val="Calibri"/></font>\n'
        "  </fonts>\n"
        '  <fills count="2">\n'
        '    <fill><patternFill patternType="none"/></fill>\n'
        '    <fill><patternFill patternType="gray125"/></fill>\n'
        "  </fills>\n"
        '  <borders count="1">\n'
        "    <border><left/><right/><top/><bottom/><diagonal/></border>\n"
        "  </borders>\n"
        '  <cellStyleXfs count="1">\n'
        '    <xf numFmtId="0" fontId="0" fillId="0" borderId="0"/>\n'
        "  </cellStyleXfs>\n"
        '  <cellXfs count="2">\n'
        '    <xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>\n'
        '    <xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/>\n'
        "  </cellXfs>\n"
        "</styleSheet>\n"
    )
    return xml_str.encode("utf-8")


def _write_deterministic_zip(output_path: Path, entries: Sequence[tuple[str, bytes]]) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arcname, data in entries:
            zinfo = zipfile.ZipInfo(filename=arcname, date_time=_FIXED_ZIP_DATETIME)
            zinfo.compress_type = zipfile.ZIP_DEFLATED
            zinfo.create_system = 0
            zinfo.external_attr = 0o644 << 16
            zf.writestr(zinfo, data)
    return output_path


def write_auditor_xlsx(
    output_path: Path,
    population_rows: Sequence[PopulationRow],
    exception_rows: Sequence[ExceptionRow],
    completeness: CompletenessReport,
    methodology_rows: Sequence[MethodologyRow],
    sample_rows: Sequence[PopulationRow] | None = None,
) -> Path:
    """Write the deterministic multi-sheet auditor XLSX workbook.

    Sheets in exact order:
      - Population
      - Exceptions
      - Completeness
      - Sample (included only when sample_rows is not None)
      - Methodology
    """
    sheets: list[tuple[str, Sequence[str], list[list[Any]]]] = []

    pop_matrix = [
        [row.to_csv_dict()[col] for col in POPULATION_CSV_COLUMNS]
        for row in population_rows
    ]
    sheets.append(("Population", POPULATION_CSV_COLUMNS, pop_matrix))

    exc_matrix = [
        [row.to_csv_dict()[col] for col in EXCEPTIONS_CSV_COLUMNS]
        for row in exception_rows
    ]
    sheets.append(("Exceptions", EXCEPTIONS_CSV_COLUMNS, exc_matrix))

    comp_dicts = completeness.to_csv_rows()
    comp_matrix = [
        [r_dict[col] for col in COMPLETENESS_CSV_COLUMNS]
        for r_dict in comp_dicts
    ]
    sheets.append(("Completeness", COMPLETENESS_CSV_COLUMNS, comp_matrix))

    if sample_rows is not None:
        sample_matrix = [
            [row.to_csv_dict()[col] for col in SAMPLE_CSV_COLUMNS]
            for row in sample_rows
        ]
        sheets.append(("Sample", SAMPLE_CSV_COLUMNS, sample_matrix))

    meth_matrix = [
        [row.to_csv_dict()[col] for col in METHODOLOGY_CSV_COLUMNS]
        for row in methodology_rows
    ]
    sheets.append(("Methodology", METHODOLOGY_CSV_COLUMNS, meth_matrix))

    sheet_names = [s[0] for s in sheets]
    sheet_count = len(sheets)

    entries: list[tuple[str, bytes]] = [
        ("[Content_Types].xml", _build_content_types_xml(sheet_count)),
        ("_rels/.rels", _build_root_rels_xml()),
        ("xl/workbook.xml", _build_workbook_xml(sheet_names)),
        ("xl/_rels/workbook.xml.rels", _build_workbook_rels_xml(sheet_count)),
        ("xl/styles.xml", _build_styles_xml()),
    ]

    for idx, (_name, headers, matrix) in enumerate(sheets, start=1):
        entries.append(
            (f"xl/worksheets/sheet{idx}.xml", _build_worksheet_xml(headers, matrix))
        )

    return _write_deterministic_zip(output_path, entries)


def read_xlsx_sheets(xlsx_path: Path) -> dict[str, list[list[str]]]:
    """Read an XLSX workbook using stdlib and return {sheet_name: rows} in workbook order."""
    with zipfile.ZipFile(xlsx_path, "r") as zf:
        wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
        rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))

        rid_to_target: dict[str, str] = {}
        for rel in rels_root.findall(f"{{{_PKG_REL_NS}}}Relationship"):
            rid = rel.attrib.get("Id", "")
            target = rel.attrib.get("Target", "")
            if rid and target:
                norm_target = target if target.startswith("xl/") else f"xl/{target.lstrip('/')}"
                rid_to_target[rid] = norm_target

        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in ss_root.findall(f"{{{_MAIN_NS}}}si"):
                texts = [t.text or "" for t in si.iter(f"{{{_MAIN_NS}}}t")]
                shared_strings.append("".join(texts))

        result: dict[str, list[list[str]]] = {}
        sheets_el = wb_root.find(f"{{{_MAIN_NS}}}sheets")
        if sheets_el is None:
            return result

        for sheet_el in sheets_el.findall(f"{{{_MAIN_NS}}}sheet"):
            name = sheet_el.attrib.get("name", "")
            rid = sheet_el.attrib.get(f"{{{_REL_NS}}}id", "")
            target_path = rid_to_target.get(rid, "")
            if not name or not target_path:
                continue

            ws_root = ET.fromstring(zf.read(target_path))
            rows_out: list[list[str]] = []
            sheet_data = ws_root.find(f"{{{_MAIN_NS}}}sheetData")
            if sheet_data is not None:
                for row_el in sheet_data.findall(f"{{{_MAIN_NS}}}row"):
                    row_vals: list[str] = []
                    for cell_el in row_el.findall(f"{{{_MAIN_NS}}}c"):
                        c_type = cell_el.attrib.get("t", "")
                        if c_type == "inlineStr":
                            texts = [t.text or "" for t in cell_el.iter(f"{{{_MAIN_NS}}}t")]
                            row_vals.append("".join(texts))
                        elif c_type == "s":
                            v_el = cell_el.find(f"{{{_MAIN_NS}}}v")
                            idx = int(v_el.text) if v_el is not None and v_el.text else 0
                            row_vals.append(shared_strings[idx] if 0 <= idx < len(shared_strings) else "")
                        else:
                            v_el = cell_el.find(f"{{{_MAIN_NS}}}v")
                            row_vals.append(v_el.text if v_el is not None and v_el.text else "")
                    rows_out.append(row_vals)
            result[name] = rows_out

        return result


def compute_sha256(file_path: Path) -> str:
    """Compute the lowercase hexadecimal SHA-256 hash of a file."""
    hasher = hashlib.sha256()
    with file_path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def _content_entries(items: Sequence[Any] | None) -> list[dict[str, str]]:
    """[{id, file, sha256}] for rule or detector definitions, sorted by id."""
    entries: list[dict[str, str]] = []
    for item in sorted(items or [], key=lambda x: x.id):
        source = Path(item.source_path) if getattr(item, "source_path", "") else None
        entries.append(
            {
                "id": item.id,
                "file": source.name if source else "",
                "sha256": compute_sha256(source) if source and source.is_file() else "",
            }
        )
    return entries


def runtime_environment() -> dict[str, str]:
    """Interpreter details that can change results (e.g. the PRNG behind --seed)."""
    return {
        "python_version": platform.python_version(),
        "python_implementation": platform.python_implementation(),
        "pyyaml_version": str(getattr(yaml, "__version__", "")),
    }


def build_manifest_parameters(
    completeness: CompletenessReport,
    policy: PolicyConfig | None = None,
    rules: Sequence[RuleDefinition] | None = None,
    detectors: Sequence[DetectorDefinition] | None = None,
    sample_size: int | None = None,
    seed: str | None = None,
    invocation: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Construct the deterministic parameters dictionary recorded in manifest.json."""
    inv = invocation or {}
    return {
        "command": "github",
        "repository": completeness.repository,
        "default_branch": completeness.default_branch,
        "from_date": completeness.window_from,
        "to_date": completeness.window_to,
        "window_start_utc": completeness.window_start_utc,
        "window_end_utc": completeness.window_end_utc,
        "sample_size": sample_size,
        "seed": seed,
        "policy_source": inv.get("policy_source", ""),
        "policy_file_sha256": policy.source_sha256 if policy else "",
        "policy": {
            "default_branch": policy.default_branch if policy else "",
            "allowed_users": list(policy.allowed_users) if policy else [],
            "allowed_teams": list(policy.allowed_teams) if policy else [],
            "emergency_label": policy.emergency_label if policy else "emergency",
            "ticket_pattern": policy.ticket_pattern if policy else "",
            "require_approval_on_latest_commit": (
                policy.require_approval_on_latest_commit if policy else False
            ),
        },
        "rules_source": inv.get("rules_source", ""),
        "rules": _content_entries(rules),
        "detectors_source": inv.get("detectors_source", ""),
        "detectors": _content_entries(detectors),
    }


def _hash_files(output_files: Sequence[Path], base_dir: Path) -> dict[str, str]:
    files_map: dict[str, str] = {}
    for file_path in sorted(output_files, key=lambda p: p.name):
        resolved = file_path.resolve()
        try:
            rel_name = resolved.relative_to(base_dir).as_posix()
        except ValueError:
            rel_name = file_path.name
        files_map[rel_name] = compute_sha256(file_path)
    return files_map


def write_manifest_json(
    output_files: Sequence[Path],
    output_path: Path,
    parameters: dict[str, Any],
    tool_name: str = APP_NAME,
    tool_version: str = __version__,
    environment: dict[str, str] | None = None,
) -> Path:
    """Write manifest.json containing SHA-256 integrity hashes for every evidence file."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    manifest = ManifestData(
        tool_name=tool_name,
        tool_version=tool_version,
        hash_algorithm="sha256",
        integrity_note=(
            "SHA-256 hashes for output file integrity verification. These evidence files are reproducible: "
            "the same command over the same closed window gives the same bytes. Run-dependent files are "
            "covered by run_manifest.json instead."
        ),
        parameters=parameters,
        files=_hash_files(output_files, output_path.parent.resolve()),
        environment=environment if environment is not None else runtime_environment(),
    )
    return _write_json(manifest.to_dict(), output_path)


def write_run_manifest_json(output_files: Sequence[Path], output_path: Path, evidence_manifest: Path) -> Path:
    """Write run_manifest.json: SHA-256 hashes for the run-dependent files, tied to manifest.json."""
    payload = {
        "tool_name": APP_NAME,
        "tool_version": __version__,
        "hash_algorithm": "sha256",
        "integrity_note": (
            "SHA-256 hashes for the run log of one particular run. These files depend on when the tool ran "
            "and are expected to differ between runs."
        ),
        "evidence_manifest": {evidence_manifest.name: compute_sha256(evidence_manifest)},
        "files": _hash_files(output_files, output_path.parent.resolve()),
    }
    return _write_json(payload, output_path)


def _verify_hash_map(base_dir: Path, files_obj: Any, label: str) -> tuple[int, list[str]]:
    failures: list[str] = []
    verified = 0
    if not isinstance(files_obj, dict) or not files_obj:
        return 0, [f"{label} is missing a non-empty 'files' mapping."]
    for rel_name, expected_entry in files_obj.items():
        if isinstance(expected_entry, dict):
            expected_hash = str(expected_entry.get("sha256") or "").strip().lower()
        else:
            expected_hash = str(expected_entry or "").strip().lower()
        if not expected_hash:
            failures.append(f"{rel_name}: empty expected SHA-256 hash in {label}")
            continue
        candidate = base_dir / rel_name
        if not candidate.is_file():
            failures.append(f"{rel_name}: file is missing ({candidate})")
            continue
        actual = compute_sha256(candidate).lower()
        if actual != expected_hash:
            failures.append(f"{rel_name}: SHA-256 mismatch (expected {expected_hash}, got {actual})")
        else:
            verified += 1
    return verified, failures


def _load_manifest(path: Path) -> tuple[dict[str, Any] | None, str]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - report any parse failure to the user
        return None, f"Failed to parse manifest JSON ({path}): {exc}"
    if not isinstance(raw, dict):
        return None, f"Manifest {path} must contain a JSON object."
    algo = str(raw.get("hash_algorithm") or "sha256").lower()
    if algo != "sha256":
        return None, f"Unsupported hash_algorithm {algo!r} in {path} (expected 'sha256')."
    return raw, ""


def verify_manifest_file(manifest_path: Path) -> tuple[bool, list[str]]:
    """Verify the SHA-256 hashes in manifest.json, and in run_manifest.json when it is present.

    Returns (all_ok, messages).
    """
    target = manifest_path / EVIDENCE_MANIFEST if manifest_path.is_dir() else manifest_path
    if not target.is_file():
        return False, [f"Manifest file not found: {target}"]

    raw, err = _load_manifest(target)
    if raw is None:
        return False, [err]
    base_dir = target.parent
    verified, failures = _verify_hash_map(base_dir, raw.get("files"), str(target))
    messages: list[str] = []

    run_target = base_dir / RUN_MANIFEST
    run_verified = 0
    if target.name != RUN_MANIFEST and run_target.is_file():
        run_raw, run_err = _load_manifest(run_target)
        if run_raw is None:
            failures.append(run_err)
        else:
            run_verified, run_failures = _verify_hash_map(base_dir, run_raw.get("files"), str(run_target))
            failures.extend(run_failures)
            tied = run_raw.get("evidence_manifest") or {}
            expected = str(tied.get(target.name) or "").lower()
            if expected and expected != compute_sha256(target).lower():
                failures.append(
                    f"{RUN_MANIFEST}: it was written for a different {target.name} (SHA-256 mismatch)"
                )

    if failures:
        return False, failures
    messages.append(f"Verified {verified} file(s) in {target}: all SHA-256 integrity checks passed.")
    if run_verified:
        messages.append(
            f"Verified {run_verified} run-log file(s) in {run_target}: all SHA-256 integrity checks passed."
        )
    return True, messages


def write_auditor_package(
    output_dir: Path,
    population_rows: Sequence[PopulationRow],
    exception_rows: Sequence[ExceptionRow],
    completeness: CompletenessReport,
    policy: PolicyConfig | None = None,
    rules: Sequence[RuleDefinition] | None = None,
    detectors: Sequence[DetectorDefinition] | None = None,
    sample_size: int | None = None,
    seed: str | None = None,
    xlsx_filename: str = "changepop.xlsx",
    run_log: RunLog | None = None,
    invocation: dict[str, str] | None = None,
) -> dict[str, Path]:
    """Write the auditor package: reproducible evidence files + manifest.json, and the run log + run_manifest.json."""
    validate_sample_args(sample_size, seed)
    output_dir.mkdir(parents=True, exist_ok=True)

    sample_rows: list[PopulationRow] | None = None
    if sample_size is not None and seed is not None:
        sample_rows = select_population_sample(population_rows, sample_size, seed)

    methodology_rows = build_methodology_rows(
        completeness=completeness,
        policy=policy,
        rules=rules,
        detectors=detectors,
        sample_size=sample_size,
        seed=seed,
    )

    paths: dict[str, Path] = {
        "population_csv": write_population_csv(population_rows, output_dir / "population.csv"),
        "exceptions_csv": write_exceptions_csv(exception_rows, output_dir / "exceptions.csv"),
        "completeness_csv": write_completeness_csv(completeness, output_dir / "completeness.csv"),
        "methodology_csv": write_methodology_csv(methodology_rows, output_dir / "methodology.csv"),
        "completeness_json": write_completeness_json(completeness, output_dir / "completeness.json"),
    }

    sample_csv_candidate = output_dir / "sample.csv"
    if sample_rows is not None:
        paths["sample_csv"] = write_sample_csv(sample_rows, sample_csv_candidate)
    elif sample_csv_candidate.exists():
        sample_csv_candidate.unlink()

    paths["xlsx"] = write_auditor_xlsx(
        output_path=output_dir / xlsx_filename,
        population_rows=population_rows,
        exception_rows=exception_rows,
        completeness=completeness,
        methodology_rows=methodology_rows,
        sample_rows=sample_rows,
    )

    evidence_files = [p for k, p in paths.items()]
    parameters = build_manifest_parameters(
        completeness=completeness,
        policy=policy,
        rules=rules,
        detectors=detectors,
        sample_size=sample_size,
        seed=seed,
        invocation=invocation,
    )
    paths["manifest_json"] = write_manifest_json(
        output_files=evidence_files,
        output_path=output_dir / EVIDENCE_MANIFEST,
        parameters=parameters,
        tool_name=completeness.tool_name,
        tool_version=completeness.tool_version,
    )

    run_manifest_path = output_dir / RUN_MANIFEST
    if run_log is not None:
        paths["run_log_json"] = write_run_log_json(run_log, output_dir / RUN_LOG_JSON)
        paths["run_log_csv"] = write_run_log_csv(run_log, output_dir / RUN_LOG_CSV)
        paths["run_manifest_json"] = write_run_manifest_json(
            [paths["run_log_json"], paths["run_log_csv"]],
            run_manifest_path,
            evidence_manifest=paths["manifest_json"],
        )
    else:
        for stale in (run_manifest_path, output_dir / RUN_LOG_JSON, output_dir / RUN_LOG_CSV):
            if stale.exists():
                stale.unlink()

    return paths


def verify_all_fixtures(
    rules_dir: Path | None = None,
    detectors_dir: Path | None = None,
    rules_fixtures_dir: Path | None = None,
    detectors_fixtures_dir: Path | None = None,
    repo_root: Path | None = None,
) -> None:
    """Verify every rule and AI detector has both positive.json and negative.json offline fixtures.

    Paths default to the checkout in the current working directory (``repo_root``), never to
    the location of the installed package: CI installs changepop into site-packages and then
    runs this gate from the repository root.
    """
    from changepop.detectors import load_detectors
    from changepop.rules import load_rules

    root = (repo_root if repo_root is not None else Path.cwd()).resolve()
    r_dir = rules_dir if rules_dir is not None else root / "rules"
    d_dir = detectors_dir if detectors_dir is not None else root / "detectors" / "ai"
    r_fix_dir = (
        rules_fixtures_dir
        if rules_fixtures_dir is not None
        else root / "tests" / "fixtures" / "m2" / "rules"
    )
    d_fix_dir = (
        detectors_fixtures_dir
        if detectors_fixtures_dir is not None
        else root / "tests" / "fixtures" / "m3" / "detectors"
    )
    for label, path in (
        ("rules directory", r_dir),
        ("detectors directory", d_dir),
        ("rule fixtures directory", r_fix_dir),
        ("detector fixtures directory", d_fix_dir),
    ):
        if not path.is_dir():
            raise FileNotFoundError(
                f"Fixture gate: {label} not found at {path}. Run the gate from the repository root "
                "or pass explicit paths."
            )

    rules = load_rules(r_dir)
    for rule in rules:
        pos_file = r_fix_dir / rule.id / "positive.json"
        neg_file = r_fix_dir / rule.id / "negative.json"
        if not pos_file.is_file():
            raise FileNotFoundError(
                f"Rule {rule.id!r} ({rule.source_path}) is missing positive fixture: {pos_file}"
            )
        if not neg_file.is_file():
            raise FileNotFoundError(
                f"Rule {rule.id!r} ({rule.source_path}) is missing negative fixture: {neg_file}"
            )

    detectors = load_detectors(d_dir)
    for det in detectors:
        pos_file = d_fix_dir / det.id / "positive.json"
        neg_file = d_fix_dir / det.id / "negative.json"
        if not pos_file.is_file():
            raise FileNotFoundError(
                f"Detector {det.id!r} ({det.source_path}) is missing positive fixture: {pos_file}"
            )
        if not neg_file.is_file():
            raise FileNotFoundError(
                f"Detector {det.id!r} ({det.source_path}) is missing negative fixture: {neg_file}"
            )
