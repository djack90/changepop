"""Data models for population rows, exception rows, completeness tracking, and auditor package."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field, replace
from typing import Any

_AI_ASSISTED_RE = re.compile(r"^yes \(\S.*\)$", re.DOTALL)


def validate_ai_assisted(value: str) -> str:
    """Return value if it is exactly 'unknown' or 'yes (<evidence>)'; raise otherwise."""
    if value == "unknown" or _AI_ASSISTED_RE.match(value or ""):
        return value
    raise ValueError(
        f"Invalid ai_assisted value {value!r}: must be "
        "'yes (<detector_id>, <confidence> confidence: <evidence>)' or 'unknown'."
    )


@dataclass(frozen=True)
class ApprovalRecord:
    """An approval review on a pull request."""

    approver: str
    approved_at: str
    commit_id: str = ""
    is_latest_commit: bool = True
    after_merge: bool = False

    def format_entry(self) -> str:
        """Format as 'approver@timestamp' (with ' (after merge)' for post-merge approvals)."""
        suffix = " (after merge)" if self.after_merge else ""
        return f"{self.approver}@{self.approved_at}{suffix}"


@dataclass(frozen=True)
class PopulationRow:
    """One row in the change-management population (PR or direct push)."""

    number: int | str
    title: str
    url: str
    author: str
    merged_by: str
    merged_at: str
    approvers: str
    final_check_status: str
    change_type: str = "pull_request"
    commit_sha: str = ""
    ticket: str = ""
    emergency: str = "no"
    ai_assisted: str = "unknown"
    ai_evidence: str = ""
    exceptions: str = ""
    base_branch: str = ""
    valid_approval_count: int = 0
    is_self_approved: bool = False
    has_post_merge_approval: bool = False
    post_merge_approvers: str = ""
    repository: str = ""

    def __post_init__(self) -> None:
        validate_ai_assisted(self.ai_assisted)

    def with_exceptions(self, exceptions_str: str) -> PopulationRow:
        """Return a copy of this row with the evaluated exceptions string set."""
        return replace(self, exceptions=exceptions_str)

    def to_csv_dict(self) -> dict[str, Any]:
        """Return ordered dictionary matching POPULATION_CSV_COLUMNS."""
        return {
            "repository": self.repository,
            "change_type": self.change_type,
            "number": self.number,
            "commit_sha": self.commit_sha,
            "title": self.title,
            "url": self.url,
            "author": self.author,
            "merged_by": self.merged_by,
            "merged_at": self.merged_at,
            "approvers": self.approvers,
            "final_check_status": self.final_check_status,
            "ticket": self.ticket,
            "emergency": self.emergency,
            "ai_assisted": self.ai_assisted,
            "exceptions": self.exceptions,
        }

    def to_rule_context(self) -> dict[str, Any]:
        """Return dictionary of fields exposed to declarative rule evaluation and explain templates."""
        ai_flag = "yes" if self.ai_assisted.startswith("yes") else "unknown"
        return {
            "repository": self.repository,
            "change_type": self.change_type,
            "number": self.number,
            "commit_sha": self.commit_sha,
            "title": self.title,
            "url": self.url,
            "author": self.author,
            "merged_by": self.merged_by,
            "merged_at": self.merged_at,
            "approvers": self.approvers,
            "final_check_status": self.final_check_status,
            "ticket": self.ticket,
            "emergency": self.emergency,
            "base_branch": self.base_branch,
            "valid_approval_count": self.valid_approval_count,
            "is_self_approved": self.is_self_approved,
            "has_post_merge_approval": self.has_post_merge_approval,
            "post_merge_approvers": self.post_merge_approvers,
            "ai_assisted": ai_flag,
            "ai_evidence": self.ai_evidence,
        }


POPULATION_CSV_COLUMNS: tuple[str, ...] = (
    "repository",
    "change_type",
    "number",
    "commit_sha",
    "title",
    "url",
    "author",
    "merged_by",
    "merged_at",
    "approvers",
    "final_check_status",
    "ticket",
    "emergency",
    "ai_assisted",
    "exceptions",
)

# Retained alias for compatibility
M1_CSV_COLUMNS: tuple[str, ...] = POPULATION_CSV_COLUMNS


@dataclass(frozen=True)
class ExceptionRow:
    """One row in the Exceptions output corresponding to a triggered rule on a population item."""

    rule_id: str
    rule_title: str
    controls: str
    change_type: str
    number: int | str
    commit_sha: str
    title: str
    url: str
    author: str
    merged_by: str
    merged_at: str
    ticket: str
    emergency: str
    ai_assisted: str
    explain: str
    repository: str = ""

    def __post_init__(self) -> None:
        validate_ai_assisted(self.ai_assisted)

    def to_csv_dict(self) -> dict[str, Any]:
        """Return ordered dictionary matching EXCEPTIONS_CSV_COLUMNS."""
        return {
            "repository": self.repository,
            "rule_id": self.rule_id,
            "rule_title": self.rule_title,
            "controls": self.controls,
            "change_type": self.change_type,
            "number": self.number,
            "commit_sha": self.commit_sha,
            "title": self.title,
            "url": self.url,
            "author": self.author,
            "merged_by": self.merged_by,
            "merged_at": self.merged_at,
            "ticket": self.ticket,
            "emergency": self.emergency,
            "ai_assisted": self.ai_assisted,
            "explain": self.explain,
        }


EXCEPTIONS_CSV_COLUMNS: tuple[str, ...] = (
    "repository",
    "rule_id",
    "rule_title",
    "controls",
    "change_type",
    "number",
    "commit_sha",
    "title",
    "url",
    "author",
    "merged_by",
    "merged_at",
    "ticket",
    "emergency",
    "ai_assisted",
    "explain",
)


@dataclass(frozen=True)
class ApiCallRecord:
    """Record of a single read-only GitHub API request (kept in the run log)."""

    sequence: int
    timestamp_utc: str
    method: str
    url: str
    params: dict[str, str]
    status_code: int
    items_returned: int
    purpose: str


@dataclass
class CompletenessCounts:
    """Facts about the audit window only. Re-running a closed window gives the same values."""

    merged_pr_count: int = 0
    landings_in_window: int = 0
    landings_reconciled_to_prs: int = 0
    direct_push_count: int = 0
    force_pushes_in_window: int = 0
    ai_assisted_count: int = 0
    population_count: int = 0
    exception_count: int = 0
    # Changes whose check runs the token was not allowed to read (see the check_runs_access limit).
    check_runs_not_readable_count: int = 0


# final_check_status for a change whose check runs the token cannot read (fine-grained personal
# access tokens cannot read check runs on private repositories), unless a readable commit status
# had already failed, which no unread check run could overturn.
CHECK_RUNS_NOT_READABLE_STATUS = "unknown (check runs not readable with this token)"


@dataclass
class RunCounts:
    """Counts that depend on when the tool ran (how far it paged back from 'now')."""

    closed_prs_inspected: int = 0
    filtered_not_merged: int = 0
    filtered_wrong_base: int = 0
    filtered_before_window: int = 0
    filtered_after_window: int = 0
    activity_events_fetched: int = 0
    landings_after_window: int = 0
    branch_commits_listed: int = 0
    post_window_approvals: int = 0
    post_window_check_runs: int = 0
    post_window_statuses: int = 0


@dataclass(frozen=True)
class PostWindowActivity:
    """One piece of activity after the window end that was left out of the evidence."""

    repository: str
    change: str
    kind: str
    timestamp: str
    detail: str


COMPLETENESS_CSV_COLUMNS: tuple[str, ...] = (
    "section",
    "key",
    "value",
)

RUN_LOG_CSV_COLUMNS: tuple[str, ...] = (
    "section",
    "key",
    "value",
    "sequence",
    "timestamp_utc",
    "method",
    "url",
    "params",
    "status_code",
    "items_returned",
    "purpose",
)

SAMPLE_CSV_COLUMNS: tuple[str, ...] = POPULATION_CSV_COLUMNS

METHODOLOGY_CSV_COLUMNS: tuple[str, ...] = (
    "section",
    "title",
    "content",
)

LANDING_SOURCE_ACTIVITY = "repository_activity_log"
LANDING_SOURCE_FALLBACK = "first_parent_commit_date"

COMPLETENESS_LIMITS: tuple[tuple[str, str], ...] = (
    (
        "closed_window_scope",
        "A pull request is in scope when it was merged into the default branch within the inclusive UTC window. "
        "A direct push is in scope when it landed on the default branch within the window (see direct_push_landings).",
    ),
    (
        "direct_push_landings",
        "Direct pushes are found from GitHub's repository activity log for the default branch, which records when each "
        "change landed and who made it. One row is written per landing (one push or one merge), not per commit inside it. "
        "A landing counts as a pull request merge only when its resulting commit belongs to a pull request merged into "
        "the default branch; anything else, including GitHub security-advisory merges from private forks, is a direct push. "
        "Where the activity log does not reach back to the window start (landing_time_source = first_parent_commit_date), "
        "the tool instead walks the default branch's first-parent history and uses each commit's committer date as its "
        "landing time. In that mode a commit created before the window but pushed during it is missed, a commit created "
        "in the window but pushed later is included, and several commits pushed together appear as separate rows.",
    ),
    (
        "force_push_history",
        "Force pushes to the default branch that appear in the repository activity log are listed as direct-push landings. "
        "History rewritten before the activity log begins, and anything only visible in the audit log, is not covered.",
    ),
    (
        "audit_log_events",
        "Events visible only in the GitHub organization or enterprise audit log (such as branch-protection admin bypasses "
        "or temporary rule disablement) are not covered; the tool never reads the audit log.",
    ),
    (
        "approvals_as_of_merge",
        "Approvals are judged as of the merge: a reviewer counts as an approver when their latest approve or "
        "request-changes review submitted before the merge is an approval. Approvals submitted after the merge but "
        "within the window are reported by the approved_after_merge rule. Reviews submitted after the window end are "
        "left out of the population and exceptions and listed in run_log as post-window activity.",
    ),
    (
        "dismissed_approvals",
        "Dismissed approvals never count. The reviews API does not say when a review was dismissed, so an approval "
        "dismissed after the window end also does not count.",
    ),
    (
        "checks_as_of_window_end",
        "The final check status uses check runs started, and commit statuses created, on or before the window end; a "
        "check run still in progress at the window end counts as pending. Later re-runs are listed in run_log.",
    ),
    (
        "check_runs_access",
        "GitHub lets only GitHub App tokens, and classic or OAuth tokens with the repo scope, read check runs on "
        "private repositories; fine-grained personal access tokens cannot. When the token cannot read a change's "
        "check runs, the run continues and final_check_status is 'FAILURE' if a commit status readable with the token "
        "had already failed by the window end (no unread check run could change that), and otherwise "
        f"'{CHECK_RUNS_NOT_READABLE_STATUS}'. counts.check_runs_not_readable_count and check_runs_not_readable "
        "(per repository) give the number of such changes. The population and exceptions are still complete: no "
        "built-in exception rule reads final_check_status, but a custom rule that does cannot be evaluated reliably "
        "for these changes. A token with the same access reproduces the same values.",
    ),
    (
        "current_state_fields",
        "Pull request titles, descriptions (searched for the ticket column), labels (the emergency column), commit "
        "messages of direct pushes, and git notes under refs/notes/ai are read as they are when the tool runs, so edits "
        "made after the window can change those values.",
    ),
    (
        "team_membership",
        "When policy.yaml lists approver teams, team membership is read when the tool runs, not as it was during the window.",
    ),
    (
        "api_listing_caps",
        "GitHub returns at most 250 commits and 3000 changed files per pull request, and at most 250 commits and 300 "
        "files per comparison. AI detectors only see what those listings return. GitHub lists check runs from at most "
        "the 1000 most recent check suites on a commit, so for a commit that stays the default-branch tip and keeps "
        "collecting scheduled runs, in-window runs can eventually drop out of the listing and change final_check_status.",
    ),
    (
        "organization_scope",
        "With --org, only repositories the token can see are inspected. The list of repositories inspected is recorded "
        "in run_log because it can change after the window; Completeness lists the repositories that contributed rows.",
    ),
    (
        "ai_detection_boundaries",
        "AI-assisted classification reports 'yes (<detector_id>, <confidence> confidence: <evidence>)' only when a "
        "configured declarative detector "
        "matches observable repository metadata; absence of a match is reported as 'unknown', never 'no' or 'human'.",
    ),
)


def _limits_default() -> list[dict[str, str]]:
    return [{"key": k, "description": desc} for k, desc in COMPLETENESS_LIMITS]


@dataclass
class CompletenessReport:
    """Facts about the audit window: scope, filters, window-only counts, and stated limits."""

    tool_name: str
    tool_version: str
    repository: str
    default_branch: str
    window_from: str
    window_to: str
    window_start_utc: str
    window_end_utc: str
    filters_applied: dict[str, Any]
    counts: CompletenessCounts = field(default_factory=CompletenessCounts)
    landing_time_source: dict[str, str] = field(default_factory=dict)
    repositories_with_changes: list[str] = field(default_factory=list)
    # Repository -> number of its changes whose check runs the token could not read (only repositories with any).
    check_runs_not_readable: dict[str, int] = field(default_factory=dict)
    limits: list[dict[str, str]] = field(default_factory=_limits_default)

    def to_dict(self) -> dict[str, Any]:
        """Serialize completeness report to a deterministic JSON-compatible dictionary."""
        return {
            "tool_name": self.tool_name,
            "tool_version": self.tool_version,
            "repository": self.repository,
            "default_branch": self.default_branch,
            "window_from": self.window_from,
            "window_to": self.window_to,
            "window_start_utc": self.window_start_utc,
            "window_end_utc": self.window_end_utc,
            "filters_applied": dict(self.filters_applied),
            "counts": asdict(self.counts),
            "landing_time_source": dict(sorted(self.landing_time_source.items())),
            "repositories_with_changes": sorted(self.repositories_with_changes),
            "check_runs_not_readable": dict(sorted(self.check_runs_not_readable.items())),
            "limits": list(self.limits),
            "run_dependent_data": "See run_log.json / run_log.csv for the API call log and post-window activity.",
        }

    def to_csv_rows(self) -> list[dict[str, Any]]:
        """Return ordered dictionaries matching COMPLETENESS_CSV_COLUMNS."""
        rows: list[dict[str, Any]] = []

        def _row(section: str, key: str, value: Any) -> None:
            rows.append({"section": section, "key": key, "value": "" if value is None else str(value)})

        for k, v in (
            ("tool_name", self.tool_name),
            ("tool_version", self.tool_version),
            ("repository", self.repository),
            ("default_branch", self.default_branch),
            ("window_from", self.window_from),
            ("window_to", self.window_to),
            ("window_start_utc", self.window_start_utc),
            ("window_end_utc", self.window_end_utc),
        ):
            _row("scope", k, v)
        for k, v in self.filters_applied.items():
            _row("filter", k, v)
        for k, v in asdict(self.counts).items():
            _row("count", k, v)
        for repo_name, source in sorted(self.landing_time_source.items()):
            _row("landing_time_source", repo_name, source)
        for repo_name in sorted(self.repositories_with_changes):
            _row("repository_with_changes", repo_name, "")
        for repo_name, count in sorted(self.check_runs_not_readable.items()):
            _row("check_runs_not_readable", repo_name, count)
        for lim in self.limits:
            _row("limit", lim["key"], lim["description"])
        _row(
            "run_dependent_data",
            "run_log",
            "The API call log and post-window activity are in run_log.json / run_log.csv, which change from run to run.",
        )
        return rows


RUN_LOG_NOTICE = (
    "This run log describes one particular run of changepop. It depends on the date and time the tool ran "
    "(for example how far it paged back from the present, and activity that happened after the audit window), "
    "so it is expected to differ between runs. It is not part of the reproducible evidence covered by manifest.json; "
    "its own SHA-256 hashes are in run_manifest.json."
)


@dataclass
class RunLog:
    """Everything that depends on when the tool ran: API call log, paging counts, post-window activity."""

    repository: str
    run_started_utc: str = ""
    run_finished_utc: str = ""
    counts: RunCounts = field(default_factory=RunCounts)
    repositories_inspected: list[str] = field(default_factory=list)
    post_window_activity: list[PostWindowActivity] = field(default_factory=list)
    api_calls: list[ApiCallRecord] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "notice": RUN_LOG_NOTICE,
            "repository": self.repository,
            "run_started_utc": self.run_started_utc,
            "run_finished_utc": self.run_finished_utc,
            "counts": asdict(self.counts),
            "repositories_inspected": list(self.repositories_inspected),
            "post_window_activity": [asdict(item) for item in self.post_window_activity],
            "api_calls": [
                {
                    "sequence": call.sequence,
                    "timestamp_utc": call.timestamp_utc,
                    "method": call.method,
                    "url": call.url,
                    "params": dict(call.params),
                    "status_code": call.status_code,
                    "items_returned": call.items_returned,
                    "purpose": call.purpose,
                }
                for call in self.api_calls
            ],
        }

    def to_csv_rows(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        blank = {c: "" for c in RUN_LOG_CSV_COLUMNS}

        def _row(section: str, key: str, value: Any) -> None:
            rows.append({**blank, "section": section, "key": key, "value": "" if value is None else str(value)})

        _row("notice", "notice", RUN_LOG_NOTICE)
        _row("run", "repository", self.repository)
        _row("run", "run_started_utc", self.run_started_utc)
        _row("run", "run_finished_utc", self.run_finished_utc)
        for k, v in asdict(self.counts).items():
            _row("run_count", k, v)
        for repo_name in self.repositories_inspected:
            _row("repository_inspected", repo_name, "")
        for item in self.post_window_activity:
            _row(
                "post_window_activity",
                f"{item.repository} {item.change}".strip(),
                f"{item.kind} at {item.timestamp}: {item.detail}",
            )
        for call in self.api_calls:
            rows.append(
                {
                    **blank,
                    "section": "api_call",
                    "key": f"call_{call.sequence}",
                    "value": f"{call.method} {call.url}",
                    "sequence": call.sequence,
                    "timestamp_utc": call.timestamp_utc,
                    "method": call.method,
                    "url": call.url,
                    "params": json.dumps(call.params, sort_keys=True, separators=(",", ":")) if call.params else "",
                    "status_code": call.status_code,
                    "items_returned": call.items_returned,
                    "purpose": call.purpose,
                }
            )
        return rows


@dataclass(frozen=True)
class MethodologyRow:
    """One section row in the Methodology sheet and methodology.csv."""

    section: str
    title: str
    content: str

    def to_csv_dict(self) -> dict[str, str]:
        """Return ordered dictionary matching METHODOLOGY_CSV_COLUMNS."""
        return {
            "section": self.section,
            "title": self.title,
            "content": self.content,
        }


@dataclass(frozen=True)
class ManifestData:
    """Integrity manifest containing SHA-256 hashes of every output file, tool version, and parameters."""

    tool_name: str
    tool_version: str
    hash_algorithm: str
    integrity_note: str
    parameters: dict[str, Any]
    files: dict[str, str]
    environment: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize manifest to a deterministic JSON-compatible dictionary."""
        return {
            "tool_name": self.tool_name,
            "tool_version": self.tool_version,
            "environment": dict(self.environment),
            "hash_algorithm": self.hash_algorithm,
            "integrity_note": self.integrity_note,
            "parameters": self.parameters,
            "files": self.files,
        }
