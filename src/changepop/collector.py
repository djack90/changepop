"""Population collector for merged pull requests, direct pushes, AI detection, and rule evaluation."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any

from changepop import APP_NAME, __version__
from changepop.detectors import (
    ChangeSignalContext,
    DetectorDefinition,
    evaluate_ai_detectors,
    load_detectors,
)
from changepop.github_client import GitHubClient
from changepop.models import (
    CHECK_RUNS_NOT_READABLE_STATUS,
    LANDING_SOURCE_ACTIVITY,
    LANDING_SOURCE_FALLBACK,
    ApprovalRecord,
    CompletenessCounts,
    CompletenessReport,
    ExceptionRow,
    PopulationRow,
    PostWindowActivity,
    RunCounts,
    RunLog,
)
from changepop.policy import PolicyConfig
from changepop.rules import RuleDefinition, evaluate_rules_for_population, load_rules

ZERO_SHA = "0" * 40
_ISO_FMT = "%Y-%m-%dT%H:%M:%SZ"


def parse_iso_timestamp(ts: str) -> datetime:
    """Parse an ISO-8601 timestamp string (e.g. 2026-03-10T14:20:00Z) to UTC datetime."""
    if ts.endswith("Z"):
        ts = ts[:-1] + "+00:00"
    dt = datetime.fromisoformat(ts)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime(_ISO_FMT)


def parse_audit_window(from_str: str, to_str: str) -> tuple[datetime, datetime, str, str]:
    """Validate YYYY-MM-DD window arguments and return inclusive UTC datetime bounds."""
    try:
        from_date = date.fromisoformat(from_str)
        to_date = date.fromisoformat(to_str)
    except ValueError as exc:
        raise ValueError(
            f"Invalid date format (expected YYYY-MM-DD): from={from_str!r}, to={to_str!r}"
        ) from exc

    if from_date > to_date:
        raise ValueError(
            f"--from ({from_str}) must not be later than --to ({to_str})."
        )

    start_dt = datetime(
        from_date.year, from_date.month, from_date.day, 0, 0, 0, tzinfo=timezone.utc
    )
    end_dt = datetime(
        to_date.year, to_date.month, to_date.day, 23, 59, 59, tzinfo=timezone.utc
    )
    return start_dt, end_dt, format_utc(start_dt), format_utc(end_dt)


def parse_repo_slug(repo_slug: str) -> tuple[str, str]:
    """Parse 'OWNER/NAME' into (owner, name)."""
    parts = [p.strip() for p in repo_slug.strip().split("/") if p.strip()]
    if len(parts) != 2:
        raise ValueError(
            f"Invalid repository identifier {repo_slug!r}. Expected 'OWNER/NAME'."
        )
    return parts[0], parts[1]


def parse_org_name(org_name: str) -> str:
    """Validate and normalize a GitHub organization name."""
    cleaned = (org_name or "").strip()
    if not cleaned or "/" in cleaned or " " in cleaned:
        raise ValueError(
            f"Invalid organization identifier {org_name!r}. Expected 'ORG_NAME'."
        )
    return cleaned


# ---------------------------------------------------------------------------
# Approvals
# ---------------------------------------------------------------------------

_DECISIVE_STATES = {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}


def _review_key(rev: dict[str, Any]) -> tuple[datetime, int]:
    return parse_iso_timestamp(rev["submitted_at"]), int(rev.get("id") or 0)


def _login(rev: dict[str, Any]) -> str:
    return ((rev.get("user") or {}).get("login") or "ghost")


def extract_active_approvals(
    reviews: list[dict[str, Any]],
    head_sha: str = "",
    require_latest_commit: bool = False,
    as_of: datetime | None = None,
) -> list[ApprovalRecord]:
    """Return each reviewer's approval in effect at `as_of` (default: now).

    - Only state-deciding reviews ('APPROVED', 'CHANGES_REQUESTED', 'DISMISSED') affect a
      reviewer's status; 'COMMENTED' and 'PENDING' reviews neither grant nor revoke approval.
    - A reviewer is an approver when their latest state-deciding review submitted at or before
      `as_of` is 'APPROVED'. A dismissed review never counts (a deliberate policy decision).
    - If require_latest_commit is True, only approvals whose commit_id matches head_sha count.
    """
    by_user: dict[str, list[dict[str, Any]]] = {}
    for rev in reviews:
        state = (rev.get("state") or "").upper()
        if state not in _DECISIVE_STATES or not rev.get("submitted_at"):
            continue
        if as_of is not None and parse_iso_timestamp(rev["submitted_at"]) > as_of:
            continue
        by_user.setdefault(_login(rev), []).append(rev)

    active: list[ApprovalRecord] = []
    for login, user_reviews in by_user.items():
        user_reviews.sort(key=_review_key)
        latest = user_reviews[-1]
        if (latest.get("state") or "").upper() != "APPROVED":
            continue
        commit_id = latest.get("commit_id") or ""
        is_latest = bool(not head_sha or not commit_id or commit_id == head_sha)
        if require_latest_commit and not is_latest:
            continue
        active.append(
            ApprovalRecord(
                approver=login,
                approved_at=latest["submitted_at"],
                commit_id=commit_id,
                is_latest_commit=is_latest,
            )
        )
    active.sort(key=lambda rec: (parse_iso_timestamp(rec.approved_at), rec.approver.lower()))
    return active


@dataclass
class ApprovalAnalysis:
    """Approval facts for one pull request, judged as of its merge (and the window end)."""

    approvers_str: str
    valid_approval_count: int
    is_self_approved: bool
    has_post_merge_approval: bool
    post_merge_approvers_str: str
    post_window_reviews: list[dict[str, Any]] = field(default_factory=list)


def analyze_pr_approvals(
    reviews: list[dict[str, Any]],
    author_login: str,
    merged_by_login: str,
    merged_at_str: str,
    head_sha: str,
    eligible_approvers: set[str] | None,
    require_latest_commit: bool,
    window_end: datetime | None = None,
) -> ApprovalAnalysis:
    """Judge approvals as of the merge time.

    - Pre-merge approvals: each reviewer's latest state-deciding review submitted at or before
      the merge. A review submitted after the merge never revokes or replaces it.
    - Post-merge approvals: APPROVED reviews submitted after the merge and on or before the
      window end. They are listed with an '(after merge)' marker and drive approved_after_merge.
    - Reviews submitted after the window end are excluded and returned as post-window activity.
    """
    merged_dt = parse_iso_timestamp(merged_at_str)
    in_window_reviews: list[dict[str, Any]] = []
    post_window: list[dict[str, Any]] = []
    for rev in reviews:
        if not rev.get("submitted_at"):
            continue
        if window_end is not None and parse_iso_timestamp(rev["submitted_at"]) > window_end:
            if (rev.get("state") or "").upper() in _DECISIVE_STATES:
                post_window.append(rev)
            continue
        in_window_reviews.append(rev)

    pre_merge_all = extract_active_approvals(
        in_window_reviews, head_sha=head_sha, require_latest_commit=False, as_of=merged_dt
    )
    pre_merge_candidates = extract_active_approvals(
        in_window_reviews,
        head_sha=head_sha,
        require_latest_commit=require_latest_commit,
        as_of=merged_dt,
    )

    latest_post_by_user: dict[str, dict[str, Any]] = {}
    for rev in sorted(in_window_reviews, key=_review_key):
        if (rev.get("state") or "").upper() != "APPROVED":
            continue
        if parse_iso_timestamp(rev["submitted_at"]) <= merged_dt:
            continue
        latest_post_by_user[_login(rev)] = rev
    post_merge_records = sorted(
        (
            ApprovalRecord(
                approver=login,
                approved_at=rev["submitted_at"],
                commit_id=rev.get("commit_id") or "",
                after_merge=True,
            )
            for login, rev in latest_post_by_user.items()
        ),
        key=lambda rec: (parse_iso_timestamp(rec.approved_at), rec.approver.lower()),
    )

    shown = sorted(
        [*pre_merge_all, *post_merge_records],
        key=lambda rec: (parse_iso_timestamp(rec.approved_at), rec.approver.lower(), rec.after_merge),
    )

    author_lower = (author_login or "").strip().lower()
    merged_by_lower = (merged_by_login or "").strip().lower()
    valid = [
        rec
        for rec in pre_merge_candidates
        if rec.approver.strip().lower() != author_lower
        and (eligible_approvers is None or rec.approver.strip().lower() in eligible_approvers)
    ]
    author_self_review = any(rec.approver.strip().lower() == author_lower for rec in pre_merge_all)
    self_merged = bool(author_lower and author_lower == merged_by_lower)

    return ApprovalAnalysis(
        approvers_str="; ".join(rec.format_entry() for rec in shown),
        valid_approval_count=len(valid),
        is_self_approved=(len(valid) == 0) and (author_self_review or self_merged),
        has_post_merge_approval=bool(post_merge_records),
        post_merge_approvers_str="; ".join(
            f"{rec.approver}@{rec.approved_at}" for rec in post_merge_records
        ),
        post_window_reviews=post_window,
    )


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------

def _statuses_list(statuses: Any) -> list[dict[str, Any]]:
    if isinstance(statuses, dict):
        return list(statuses.get("statuses") or [])
    return list(statuses or [])


def _run_started(run: dict[str, Any]) -> str:
    return run.get("started_at") or run.get("completed_at") or ""


def compute_final_check_status(
    check_runs: list[dict[str, Any]],
    statuses: Any,
    as_of: datetime | None = None,
) -> str:
    """Compute the check status of a commit, optionally as of a point in time.

    Check runs are deduplicated by (app_id, name) and commit statuses by context, keeping the
    latest, so a re-run that succeeded supersedes an earlier failure. With `as_of`, check runs
    started and statuses created after it are ignored, and a run that had not completed by
    then counts as pending. Returns 'FAILURE', 'PENDING', 'SUCCESS', 'NEUTRAL' or 'NONE'.
    """
    latest_runs: dict[tuple[Any, str], tuple[str, int, dict[str, Any]]] = {}
    for run in check_runs:
        started = _run_started(run)
        if as_of is not None and started and parse_iso_timestamp(started) > as_of:
            continue
        key = ((run.get("app") or {}).get("id"), run.get("name") or "")
        run_id = int(run.get("id") or 0)
        prev = latest_runs.get(key)
        if prev is None or (started, run_id) >= (prev[0], prev[1]):
            latest_runs[key] = (started, run_id, run)

    latest_statuses: dict[str, tuple[str, int, dict[str, Any]]] = {}
    for st in _statuses_list(statuses):
        created = st.get("created_at") or st.get("updated_at") or ""
        if as_of is not None and created and parse_iso_timestamp(created) > as_of:
            continue
        ctx = st.get("context") or "default"
        st_id = int(st.get("id") or 0)
        prev = latest_statuses.get(ctx)
        if prev is None or (created, st_id) >= (prev[0], prev[1]):
            latest_statuses[ctx] = (created, st_id, st)

    if not latest_runs and not latest_statuses:
        return "NONE"

    failure_conclusions = {
        "failure",
        "timed_out",
        "cancelled",
        "action_required",
        "startup_failure",
        "stale",
    }
    has_failure = has_pending = has_success = False

    for _started, _rid, run in latest_runs.values():
        status = (run.get("status") or "").lower()
        conclusion = (run.get("conclusion") or "").lower()
        completed_at = run.get("completed_at") or ""
        finished_by_then = (
            as_of is None or not completed_at or parse_iso_timestamp(completed_at) <= as_of
        )
        if status != "completed" or not conclusion or not finished_by_then:
            has_pending = True
        elif conclusion in failure_conclusions:
            has_failure = True
        elif conclusion == "success":
            has_success = True

    for _created, _sid, st in latest_statuses.values():
        state = (st.get("state") or "").lower()
        if state in {"failure", "error"}:
            has_failure = True
        elif state == "pending":
            has_pending = True
        elif state == "success":
            has_success = True

    if has_failure:
        return "FAILURE"
    if has_pending:
        return "PENDING"
    if has_success:
        return "SUCCESS"
    return "NEUTRAL"


def post_window_checks(
    check_runs: list[dict[str, Any]], statuses: Any, window_end: datetime
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (check runs started or completed after window_end, statuses created after it)."""
    late_runs = []
    for run in check_runs:
        stamps = [s for s in (run.get("started_at"), run.get("completed_at")) if s]
        if any(parse_iso_timestamp(s) > window_end for s in stamps):
            late_runs.append(run)
    late_statuses = [
        st
        for st in _statuses_list(statuses)
        if (st.get("created_at") or "") and parse_iso_timestamp(st["created_at"]) > window_end
    ]
    return late_runs, late_statuses


# ---------------------------------------------------------------------------
# Default-branch landings (direct-push reconciliation)
# ---------------------------------------------------------------------------

@dataclass
class Landing:
    """One change landing on the default branch (a push or a merge)."""

    after: str
    before: str
    timestamp: str
    actor: str
    activity_type: str


@dataclass
class LandingScan:
    landings: list[Landing]
    source: str
    after_window: list[Landing]
    activity_events_fetched: int = 0
    branch_commits_listed: int = 0


def find_default_branch_landings(
    client: GitHubClient,
    owner: str,
    repo: str,
    branch: str,
    start_dt: datetime,
    end_dt: datetime,
    repo_created_at: str = "",
    per_page: int = 100,
) -> LandingScan:
    """Find every change that landed on the default branch inside the window.

    Primary source: the repository activity log (GET /repos/{o}/{r}/activity), which records
    each push or merge to refs/heads/<branch> with the time it landed and who made it. It is
    used when it reaches back past the window start (or the repository is younger than the
    window). Otherwise the default branch's first-parent history is walked and each commit's
    committer date stands in for its landing time.
    """
    start_iso = format_utc(start_dt)
    events, reached = client.list_branch_activity(
        owner, repo, branch, stop_before_iso=start_iso, per_page=per_page
    )
    repo_is_younger = bool(repo_created_at) and parse_iso_timestamp(repo_created_at) >= start_dt
    if events is not None and (reached or (repo_is_younger and events)):
        landings: list[Landing] = []
        after_window: list[Landing] = []
        for ev in events:
            ts_str = str(ev.get("timestamp") or "")
            after = str(ev.get("after") or "")
            if not ts_str or not after or after == ZERO_SHA:
                continue  # branch deletion or malformed event: nothing landed
            landing = Landing(
                after=after,
                before=str(ev.get("before") or ""),
                timestamp=format_utc(parse_iso_timestamp(ts_str)),
                actor=str((ev.get("actor") or {}).get("login") or ""),
                activity_type=str(ev.get("activity_type") or ""),
            )
            ts = parse_iso_timestamp(ts_str)
            if start_dt <= ts <= end_dt:
                landings.append(landing)
            elif ts > end_dt:
                after_window.append(landing)
        return LandingScan(
            landings=landings,
            source=LANDING_SOURCE_ACTIVITY,
            after_window=after_window,
            activity_events_fetched=len(events),
        )

    # Fallback: first-parent walk using committer dates.
    commits = client.list_branch_commits(owner, repo, branch, since_iso=start_iso, per_page=per_page)
    by_sha = {str(c.get("sha") or ""): c for c in commits if c.get("sha")}
    landings = []
    after_window = []
    sha = str(commits[0].get("sha") or "") if commits else ""
    seen: set[str] = set()
    while sha and sha in by_sha and sha not in seen:
        seen.add(sha)
        item = by_sha[sha]
        commit_obj = item.get("commit") or {}
        date_str = (commit_obj.get("committer") or {}).get("date") or (commit_obj.get("author") or {}).get("date") or ""
        parents = [str(p.get("sha") or "") for p in (item.get("parents") or [])]
        landing = Landing(
            after=sha,
            before=parents[0] if parents else "",
            timestamp=format_utc(parse_iso_timestamp(date_str)) if date_str else "",
            actor=str((item.get("committer") or {}).get("login") or (commit_obj.get("committer") or {}).get("name") or ""),
            activity_type="first_parent_commit",
        )
        if date_str:
            ts = parse_iso_timestamp(date_str)
            if start_dt <= ts <= end_dt:
                landings.append(landing)
            elif ts > end_dt:
                after_window.append(landing)
        sha = parents[0] if parents else ""
    landings.reverse()
    return LandingScan(
        landings=landings,
        source=LANDING_SOURCE_FALLBACK,
        after_window=after_window,
        activity_events_fetched=len(events or []),
        branch_commits_listed=len(commits),
    )


def _commit_message(item: dict[str, Any]) -> str:
    return ((item.get("commit") or {}).get("message") or "")


# ---------------------------------------------------------------------------
# Collection
# ---------------------------------------------------------------------------

def _check_status_and_late(
    client: GitHubClient,
    owner: str,
    repo: str,
    sha: str,
    end_dt: datetime,
    per_page: int,
    repo_name: str,
    change_label: str,
    run_counts: RunCounts,
    post_window: list[PostWindowActivity],
) -> tuple[str, bool]:
    """Return (final_check_status, check_runs_readable) for a commit as of the window end.

    When the token may not read check runs, commit statuses are still read: a status that had
    failed by the window end gives 'FAILURE' (no unread check run could change that); anything
    else gives CHECK_RUNS_NOT_READABLE_STATUS.
    """
    fetched_runs = client.list_commit_check_runs(owner, repo, sha, per_page=per_page)
    runs_readable = fetched_runs is not None
    check_runs = fetched_runs or []
    statuses = client.list_commit_statuses(owner, repo, sha, per_page=per_page)
    late_runs, late_statuses = post_window_checks(check_runs, statuses, end_dt)
    run_counts.post_window_check_runs += len(late_runs)
    run_counts.post_window_statuses += len(late_statuses)
    # One summary line per change: a commit that stays the branch tip can collect hundreds of
    # scheduled runs after the window, and each one is not worth its own row.
    if late_runs:
        names = sorted({str(run.get("name") or "") for run in late_runs})
        post_window.append(
            PostWindowActivity(
                repository=repo_name,
                change=change_label,
                kind="check_run",
                timestamp=max(run.get("completed_at") or run.get("started_at") or "" for run in late_runs),
                detail=f"{len(late_runs)} check run(s) started or finished after the window end, "
                f"not used for final_check_status: {', '.join(names)}",
            )
        )
    if late_statuses:
        contexts = sorted({str(st.get("context") or "default") for st in late_statuses})
        post_window.append(
            PostWindowActivity(
                repository=repo_name,
                change=change_label,
                kind="commit_status",
                timestamp=max(st.get("created_at") or "" for st in late_statuses),
                detail=f"{len(late_statuses)} commit status(es) created after the window end, "
                f"not used for final_check_status: {', '.join(contexts)}",
            )
        )
    if not runs_readable:
        from_statuses = compute_final_check_status([], statuses, as_of=end_dt)
        return ("FAILURE" if from_statuses == "FAILURE" else CHECK_RUNS_NOT_READABLE_STATUS), False
    return compute_final_check_status(check_runs, statuses, as_of=end_dt), True


def _sort_key(row: PopulationRow) -> tuple[Any, ...]:
    return (
        parse_iso_timestamp(row.merged_at),
        row.repository.lower(),
        0 if row.change_type == "pull_request" else 1,
        int(row.number) if isinstance(row.number, int) or str(row.number).isdigit() else 0,
        row.commit_sha,
    )


def collect_population_and_exceptions(
    client: GitHubClient,
    repo_slug: str,
    from_date: str,
    to_date: str,
    policy: PolicyConfig | None = None,
    rules: list[RuleDefinition] | None = None,
    detectors: list[DetectorDefinition] | None = None,
    reconcile_direct_pushes: bool = True,
    evaluate_ai: bool = True,
    per_page: int = 100,
    repo_meta_override: dict[str, Any] | None = None,
    eligible_approvers_override: set[str] | None = None,
    has_eligible_override: bool = False,
) -> tuple[list[PopulationRow], list[ExceptionRow], CompletenessReport, RunLog]:
    """Collect the merged PR and direct-push population, evaluate AI detectors, and run exception rules.

    Returns (rows, exceptions, completeness, run_log). Completeness holds only facts about the
    window; run_log holds everything that depends on when the tool ran.
    """
    run_started = client.now()
    active_policy = policy if policy is not None else PolicyConfig()
    active_rules = rules if rules is not None else load_rules()
    active_detectors: list[DetectorDefinition] = (
        (detectors if detectors is not None else load_detectors())
        if evaluate_ai
        else []
    )

    needs_changed_files = any(d.pattern_type == "changed_path" for d in active_detectors)
    notes_refs = sorted(
        {str(d.pattern["ref"]).strip() for d in active_detectors if d.pattern_type == "git_notes"}
    )

    owner, repo = parse_repo_slug(repo_slug)
    full_repo_name = f"{owner}/{repo}"
    start_dt, end_dt, start_iso, end_iso = parse_audit_window(from_date, to_date)

    if repo_meta_override is not None and repo_meta_override.get("default_branch"):
        repo_meta = repo_meta_override
    else:
        repo_meta = client.get_repository(owner, repo)
    api_default_branch = repo_meta.get("default_branch") or ""
    default_branch = active_policy.default_branch or api_default_branch
    if not default_branch:
        raise RuntimeError(
            f"Could not determine default_branch for repository {owner}/{repo}."
        )

    if has_eligible_override:
        eligible_approvers = eligible_approvers_override
    else:
        eligible_approvers = active_policy.resolve_eligible_approvers(client, default_org=owner)

    git_notes_by_ref: dict[str, dict[str, str]] = {}
    for ref_name in notes_refs:
        git_notes_by_ref[ref_name] = client.get_git_notes_map(owner, repo, notes_ref=ref_name)

    counts = CompletenessCounts()
    run_counts = RunCounts()
    post_window: list[PostWindowActivity] = []
    matched_prs: list[dict[str, Any]] = []

    # Pull requests are listed newest-updated first. merged_at <= updated_at always holds, so
    # once a PR was last updated before the window start, no later page can hold an in-window merge.
    page = 1
    while True:
        pulls_page = client.list_closed_pulls_page(
            owner=owner, repo=repo, base_branch=default_branch, page=page, per_page=per_page
        )
        if not pulls_page:
            break
        stop_after_page = False
        for pr in pulls_page:
            run_counts.closed_prs_inspected += 1
            if (pr.get("base") or {}).get("ref") != default_branch:
                run_counts.filtered_wrong_base += 1
                continue
            merged_at_str = pr.get("merged_at")
            if not merged_at_str:
                run_counts.filtered_not_merged += 1
            else:
                merged_dt = parse_iso_timestamp(merged_at_str)
                if merged_dt < start_dt:
                    run_counts.filtered_before_window += 1
                elif merged_dt > end_dt:
                    run_counts.filtered_after_window += 1
                else:
                    matched_prs.append(pr)
            updated_at_str = pr.get("updated_at")
            if updated_at_str and parse_iso_timestamp(updated_at_str) < start_dt:
                stop_after_page = True
        if len(pulls_page) < per_page or stop_after_page:
            break
        page += 1

    matched_prs.sort(key=lambda pr: (parse_iso_timestamp(pr["merged_at"]), int(pr["number"])))

    known_pr_commit_shas: set[str] = set()
    population_rows: list[PopulationRow] = []

    for pr_summary in matched_prs:
        pr_number = int(pr_summary["number"])
        change_label = f"PR #{pr_number}"
        pr_detail = client.get_pull(owner, repo, pr_number)

        author_login = (pr_detail.get("user") or {}).get("login") or "ghost"
        merged_by_login = (pr_detail.get("merged_by") or {}).get("login") or ""
        merged_at_str = pr_detail.get("merged_at") or pr_summary["merged_at"]
        head_obj = pr_detail.get("head") or pr_summary.get("head") or {}
        head_sha = head_obj.get("sha") or ""
        head_ref = head_obj.get("ref") or ""
        merge_commit_sha = (
            pr_detail.get("merge_commit_sha") or pr_summary.get("merge_commit_sha") or head_sha
        )
        for sha in (head_sha, merge_commit_sha):
            if sha:
                known_pr_commit_shas.add(sha)

        pr_commits: list[dict[str, Any]] = []
        if reconcile_direct_pushes or active_detectors:
            pr_commits = client.list_pull_commits(owner, repo, pr_number, per_page=per_page)
            for c_item in pr_commits:
                if c_item.get("sha"):
                    known_pr_commit_shas.add(c_item["sha"])

        changed_files: list[str] = []
        if needs_changed_files:
            changed_files = [
                str(f.get("filename"))
                for f in client.list_pull_files(owner, repo, pr_number, per_page=per_page)
                if f.get("filename")
            ]

        reviews = client.list_pull_reviews(owner, repo, pr_number, per_page=per_page)
        approval = analyze_pr_approvals(
            reviews=reviews,
            author_login=author_login,
            merged_by_login=merged_by_login,
            merged_at_str=merged_at_str,
            head_sha=head_sha,
            eligible_approvers=eligible_approvers,
            require_latest_commit=active_policy.require_approval_on_latest_commit,
            window_end=end_dt,
        )
        run_counts.post_window_approvals += sum(
            1 for rev in approval.post_window_reviews if (rev.get("state") or "").upper() == "APPROVED"
        )
        for rev in approval.post_window_reviews:
            post_window.append(
                PostWindowActivity(
                    repository=full_repo_name,
                    change=change_label,
                    kind="review",
                    timestamp=rev.get("submitted_at") or "",
                    detail=f"{_login(rev)} {(rev.get('state') or '').upper()}",
                )
            )

        if head_sha:
            final_check_status, runs_readable = _check_status_and_late(
                client, owner, repo, head_sha, end_dt, per_page,
                full_repo_name, change_label, run_counts, post_window,
            )
            if not runs_readable:
                counts.check_runs_not_readable_count += 1
        else:
            final_check_status = "NONE"

        title_str = pr_detail.get("title") or pr_summary.get("title") or ""
        body_str = pr_detail.get("body") or pr_summary.get("body") or ""
        ticket_str = active_policy.extract_ticket(title_str, head_ref, body_str)
        labels = (
            pr_detail.get("labels") if pr_detail.get("labels") is not None else pr_summary.get("labels")
        )
        emergency_str = "yes" if active_policy.is_emergency_labeled(labels) else "no"

        if active_detectors:
            ai_flag, ai_evidence_str, ai_col_str = evaluate_ai_detectors(
                active_detectors,
                ChangeSignalContext(
                    author=author_login,
                    branch_ref=head_ref,
                    pr_body=body_str,
                    commits=pr_commits,
                    changed_files=changed_files,
                    git_notes_by_ref=git_notes_by_ref,
                ),
            )
            if ai_flag == "yes":
                counts.ai_assisted_count += 1
        else:
            ai_evidence_str, ai_col_str = "", "unknown"

        population_rows.append(
            PopulationRow(
                repository=full_repo_name,
                change_type="pull_request",
                number=pr_number,
                commit_sha=merge_commit_sha,
                title=title_str,
                url=pr_detail.get("html_url") or pr_summary.get("html_url") or "",
                author=author_login,
                merged_by=merged_by_login,
                merged_at=merged_at_str,
                approvers=approval.approvers_str,
                final_check_status=final_check_status,
                ticket=ticket_str,
                emergency=emergency_str,
                ai_assisted=ai_col_str,
                ai_evidence=ai_evidence_str,
                base_branch=default_branch,
                valid_approval_count=approval.valid_approval_count,
                is_self_approved=approval.is_self_approved,
                has_post_merge_approval=approval.has_post_merge_approval,
                post_merge_approvers=approval.post_merge_approvers_str,
            )
        )

    counts.merged_pr_count = len(population_rows)
    landing_source = ""

    if reconcile_direct_pushes:
        scan = find_default_branch_landings(
            client, owner, repo, default_branch, start_dt, end_dt,
            repo_created_at=str(repo_meta.get("created_at") or ""), per_page=per_page,
        )
        landing_source = scan.source
        run_counts.activity_events_fetched += scan.activity_events_fetched
        run_counts.branch_commits_listed += scan.branch_commits_listed
        # Later landings are not about the window's changes, so they are counted, not listed.
        run_counts.landings_after_window += len(scan.after_window)

        for landing in scan.landings:
            counts.landings_in_window += 1
            if landing.activity_type == "force_push":
                counts.force_pushes_in_window += 1
            after = landing.after
            if after in known_pr_commit_shas:
                counts.landings_reconciled_to_prs += 1
                continue
            associated = client.list_commit_pulls(owner, repo, after, per_page=per_page)
            if any(
                pr.get("merged_at") and (pr.get("base") or {}).get("ref") == default_branch
                for pr in associated
            ):
                counts.landings_reconciled_to_prs += 1
                continue

            counts.direct_push_count += 1
            change_label = f"direct push {after[:12]}"
            if landing.before and landing.before != ZERO_SHA:
                comparison = client.compare_commits(owner, repo, landing.before, after)
                landing_commits = list(comparison.get("commits") or [])
                landing_files = [str(f.get("filename")) for f in (comparison.get("files") or []) if f.get("filename")]
            else:
                comparison = {}
                landing_commits, landing_files = [], []
            head_item = next((c for c in landing_commits if c.get("sha") == after), None)
            if head_item is None:
                head_item = client.get_commit_detail(owner, repo, after)
                if not landing_commits:
                    landing_commits = [head_item]
                    landing_files = [str(f.get("filename")) for f in (head_item.get("files") or []) if f.get("filename")]

            raw_message = _commit_message(head_item)
            first_line = raw_message.splitlines()[0].strip() if raw_message else ""
            head_commit_obj = head_item.get("commit") or {}
            author_name = (
                (head_item.get("author") or {}).get("login")
                or (head_commit_obj.get("author") or {}).get("name")
                or "unknown"
            )
            pusher = landing.actor or (
                (head_item.get("committer") or {}).get("login")
                or (head_commit_obj.get("committer") or {}).get("name")
                or author_name
            )
            all_messages = "\n".join(_commit_message(c) for c in landing_commits) or raw_message
            ticket_str = active_policy.extract_ticket(raw_message, all_messages)

            if active_detectors:
                ai_flag, ai_evidence_str, ai_col_str = evaluate_ai_detectors(
                    active_detectors,
                    ChangeSignalContext(
                        author=author_name,
                        branch_ref="",
                        pr_body=raw_message,
                        commits=landing_commits,
                        changed_files=landing_files if needs_changed_files else [],
                        git_notes_by_ref=git_notes_by_ref,
                    ),
                )
                if ai_flag == "yes":
                    counts.ai_assisted_count += 1
            else:
                ai_evidence_str, ai_col_str = "", "unknown"

            final_check_status, runs_readable = _check_status_and_late(
                client, owner, repo, after, end_dt, per_page,
                full_repo_name, change_label, run_counts, post_window,
            )
            if not runs_readable:
                counts.check_runs_not_readable_count += 1

            population_rows.append(
                PopulationRow(
                    repository=full_repo_name,
                    change_type="direct_push",
                    number="",
                    commit_sha=after,
                    title=first_line,
                    url=head_item.get("html_url") or f"https://github.com/{owner}/{repo}/commit/{after}",
                    author=author_name,
                    merged_by=pusher,
                    merged_at=landing.timestamp,
                    approvers="",
                    final_check_status=final_check_status,
                    ticket=ticket_str,
                    emergency="no",
                    ai_assisted=ai_col_str,
                    ai_evidence=ai_evidence_str,
                    base_branch=default_branch,
                    valid_approval_count=0,
                    is_self_approved=False,
                    has_post_merge_approval=False,
                    post_merge_approvers="",
                )
            )

    population_rows.sort(key=_sort_key)
    evaluated_rows, exception_rows = evaluate_rules_for_population(population_rows, active_rules)
    counts.population_count = len(evaluated_rows)
    counts.exception_count = len(exception_rows)

    completeness = CompletenessReport(
        tool_name=APP_NAME,
        tool_version=__version__,
        repository=full_repo_name,
        default_branch=default_branch,
        window_from=from_date,
        window_to=to_date,
        window_start_utc=start_iso,
        window_end_utc=end_iso,
        filters_applied=_filters(active_policy, active_detectors, reconcile_direct_pushes, default_branch, start_iso, end_iso),
        counts=counts,
        landing_time_source={full_repo_name: landing_source} if landing_source else {},
        repositories_with_changes=[full_repo_name] if evaluated_rows else [],
        check_runs_not_readable=(
            {full_repo_name: counts.check_runs_not_readable_count} if counts.check_runs_not_readable_count else {}
        ),
    )
    run_log = RunLog(
        repository=full_repo_name,
        run_started_utc=run_started,
        run_finished_utc=client.now(),
        counts=run_counts,
        repositories_inspected=[full_repo_name],
        post_window_activity=sorted(post_window, key=lambda a: (a.timestamp, a.repository, a.change, a.kind, a.detail)),
        api_calls=list(client.api_calls),
    )
    return evaluated_rows, exception_rows, completeness, run_log


def _filters(
    policy: PolicyConfig,
    detectors: list[DetectorDefinition],
    reconcile_direct_pushes: bool,
    base_branch: str,
    start_iso: str,
    end_iso: str,
) -> dict[str, Any]:
    return {
        "pull_request_state": "closed",
        "merged": True,
        "base_branch": base_branch,
        "default_branch_override": bool(policy.default_branch),
        "merged_at_gte": start_iso,
        "merged_at_lte": end_iso,
        "reconcile_direct_pushes": reconcile_direct_pushes,
        "direct_push_landed_at_gte": start_iso,
        "direct_push_landed_at_lte": end_iso,
        "approvals_judged_as_of": "merge time; reviews after the window end excluded",
        "checks_judged_as_of": f"window end ({end_iso})",
        "evaluate_ai_detectors": bool(detectors),
        "allowed_approvers_restricted": policy.has_approver_restriction(),
        "require_approval_on_latest_commit": policy.require_approval_on_latest_commit,
        "emergency_label": policy.emergency_label,
        "ticket_pattern": policy.ticket_pattern,
    }


def collect_org_population_and_exceptions(
    client: GitHubClient,
    org_name: str,
    from_date: str,
    to_date: str,
    policy: PolicyConfig | None = None,
    rules: list[RuleDefinition] | None = None,
    detectors: list[DetectorDefinition] | None = None,
    reconcile_direct_pushes: bool = True,
    evaluate_ai: bool = True,
    per_page: int = 100,
) -> tuple[list[PopulationRow], list[ExceptionRow], CompletenessReport, RunLog]:
    """Collect a unified population across all repositories in a GitHub organization."""
    run_started = client.now()
    org = parse_org_name(org_name)
    _start_dt, _end_dt, start_iso, end_iso = parse_audit_window(from_date, to_date)

    active_policy = policy if policy is not None else PolicyConfig()
    active_rules = rules if rules is not None else load_rules()
    active_detectors: list[DetectorDefinition] = (
        (detectors if detectors is not None else load_detectors()) if evaluate_ai else []
    )

    org_repos = client.list_org_repos(org, per_page=per_page)
    eligible_approvers = active_policy.resolve_eligible_approvers(client, default_org=org)

    total = CompletenessCounts()
    total_run = RunCounts()
    all_rows: list[PopulationRow] = []
    inspected: list[str] = []
    landing_sources: dict[str, str] = {}
    checks_unreadable: dict[str, int] = {}
    post_window: list[PostWindowActivity] = []

    for repo_item in org_repos:
        repo_name = (repo_item.get("name") or "").strip()
        full_name = (repo_item.get("full_name") or "").strip() or (f"{org}/{repo_name}" if repo_name else "")
        if not full_name:
            continue
        if repo_item.get("size") == 0 and not repo_item.get("default_branch") and not active_policy.default_branch:
            continue  # uninitialized repository: nothing can have merged

        inspected.append(full_name)
        repo_rows, _exc, repo_comp, repo_log = collect_population_and_exceptions(
            client=client,
            repo_slug=full_name,
            from_date=from_date,
            to_date=to_date,
            policy=active_policy,
            rules=[],
            detectors=active_detectors,
            reconcile_direct_pushes=reconcile_direct_pushes,
            evaluate_ai=evaluate_ai,
            per_page=per_page,
            repo_meta_override=repo_item,
            eligible_approvers_override=eligible_approvers,
            has_eligible_override=True,
        )
        all_rows.extend(repo_rows)
        landing_sources.update(repo_comp.landing_time_source)
        checks_unreadable.update(repo_comp.check_runs_not_readable)
        post_window.extend(repo_log.post_window_activity)
        for name in vars(total):
            setattr(total, name, getattr(total, name) + getattr(repo_comp.counts, name))
        for name in vars(total_run):
            setattr(total_run, name, getattr(total_run, name) + getattr(repo_log.counts, name))

    all_rows.sort(key=_sort_key)
    evaluated_rows, exception_rows = evaluate_rules_for_population(all_rows, active_rules)
    total.population_count = len(evaluated_rows)
    total.exception_count = len(exception_rows)

    branch_summary = active_policy.default_branch if active_policy.default_branch else "<per-repository>"
    filters = _filters(active_policy, active_detectors, reconcile_direct_pushes, branch_summary, start_iso, end_iso)
    filters = {"organization": org, **filters}

    completeness = CompletenessReport(
        tool_name=APP_NAME,
        tool_version=__version__,
        repository=f"org:{org}",
        default_branch=branch_summary,
        window_from=from_date,
        window_to=to_date,
        window_start_utc=start_iso,
        window_end_utc=end_iso,
        filters_applied=filters,
        counts=total,
        landing_time_source={k: v for k, v in landing_sources.items() if any(r.repository == k for r in evaluated_rows)},
        repositories_with_changes=sorted({r.repository for r in evaluated_rows}),
        check_runs_not_readable=dict(sorted(checks_unreadable.items())),
    )
    run_log = RunLog(
        repository=f"org:{org}",
        run_started_utc=run_started,
        run_finished_utc=client.now(),
        counts=total_run,
        repositories_inspected=inspected,
        post_window_activity=sorted(post_window, key=lambda a: (a.timestamp, a.repository, a.change, a.kind, a.detail)),
        api_calls=list(client.api_calls),
    )
    return evaluated_rows, exception_rows, completeness, run_log


def collect_population(
    client: GitHubClient,
    repo_slug: str,
    from_date: str,
    to_date: str,
    policy: PolicyConfig | None = None,
    rules: list[RuleDefinition] | None = None,
    reconcile_direct_pushes: bool = False,
    evaluate_ai: bool = False,
    per_page: int = 100,
) -> tuple[list[PopulationRow], CompletenessReport]:
    """Collect the population and completeness report (M1-compatible wrapper)."""
    rows, _exceptions, completeness, _run_log = collect_population_and_exceptions(
        client=client,
        repo_slug=repo_slug,
        from_date=from_date,
        to_date=to_date,
        policy=policy,
        rules=rules,
        reconcile_direct_pushes=reconcile_direct_pushes,
        evaluate_ai=evaluate_ai,
        per_page=per_page,
    )
    return rows, completeness
