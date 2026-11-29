"""Offline test suite for Milestone 1 population collection and completeness logging."""

from __future__ import annotations

import csv
import json
import urllib.parse
from pathlib import Path
from typing import Any

import pytest

from changepop.auth import resolve_github_token
from changepop.collector import (
    collect_population,
    collect_population_and_exceptions,
    compute_final_check_status,
    extract_active_approvals,
    parse_audit_window,
    parse_repo_slug,
)
from changepop.exporter import write_completeness_json, write_population_csv
from changepop.github_client import (
    GitHubClient,
    NetworkPolicyViolationError,
    ReadOnlyViolationError,
)
from changepop.models import M1_CSV_COLUMNS

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "m1"


def _build_fixture_transport():
    """Return an offline transport backed by recorded JSON fixtures in tests/fixtures/m1."""
    routes: dict[str, str] = {
        "/repos/acme/sample-service": "repo.json",
        "/repos/acme/sample-service/pulls": "pulls_page1.json",
        "/repos/acme/sample-service/pulls/101": "pull_101.json",
        "/repos/acme/sample-service/pulls/103": "pull_103.json",
        "/repos/acme/sample-service/pulls/101/reviews": "reviews_101.json",
        "/repos/acme/sample-service/pulls/103/reviews": "reviews_103.json",
        "/repos/acme/sample-service/commits/sha101/check-runs": "check_runs_sha101.json",
        "/repos/acme/sample-service/commits/sha101/statuses": "statuses_sha101.json",
        "/repos/acme/sample-service/commits/sha103/check-runs": "check_runs_sha103.json",
        "/repos/acme/sample-service/commits/sha103/statuses": "statuses_sha103.json",
    }

    def transport(
        full_url: str, headers: dict[str, str]
    ) -> tuple[int, dict[str, str], bytes]:
        assert headers.get("Accept") == "application/vnd.github+json"
        parsed = urllib.parse.urlparse(full_url)
        fixture_name = routes.get(parsed.path)
        if not fixture_name:
            raise AssertionError(f"Unmapped offline fixture path: {parsed.path}")
        body = (FIXTURES_DIR / fixture_name).read_bytes()
        return 200, {"content-type": "application/json"}, body

    return transport


def test_m1_collect_population_and_export(tmp_path: Path) -> None:
    """Verify full M1 collection, filtering, completeness counts, and CSV/JSON export."""
    client = GitHubClient(
        token="test-token",
        transport=_build_fixture_transport(),
        clock=lambda: "2026-04-01T00:00:00Z",
    )

    rows, _exceptions, completeness, run_log = collect_population_and_exceptions(
        client=client,
        repo_slug="acme/sample-service",
        from_date="2026-03-01",
        to_date="2026-03-15",
        reconcile_direct_pushes=False,
        evaluate_ai=False,
    )
    rows_m1, _comp_m1 = collect_population(
        client=GitHubClient(token="test-token", transport=_build_fixture_transport()),
        repo_slug="acme/sample-service",
        from_date="2026-03-01",
        to_date="2026-03-15",
    )
    assert [r.number for r in rows_m1] == [r.number for r in rows]

    # Only PR #101 (exact start) and PR #103 (exact end) belong in the window
    assert len(rows) == 2
    assert [r.number for r in rows] == [101, 103]

    row_101 = rows[0]
    assert row_101.title == "Merged at exact start of window"
    assert row_101.url == "https://github.com/acme/sample-service/pull/101"
    assert row_101.author == "alice"
    assert row_101.merged_by == "release-bot"
    assert row_101.merged_at == "2026-03-01T00:00:00Z"
    assert (
        row_101.approvers
        == "reviewer-one@2026-02-28T23:10:00Z; reviewer-two@2026-02-28T23:30:00Z"
    )
    assert row_101.final_check_status == "SUCCESS"

    row_103 = rows[1]
    assert row_103.title == "Merged at exact end of window"
    assert row_103.author == "bob"
    assert row_103.merged_by == "bob"
    assert row_103.merged_at == "2026-03-15T23:59:59Z"
    assert row_103.approvers == ""
    assert row_103.final_check_status == "FAILURE"

    # Window facts live in Completeness; paging counts and the API log live in the run log
    assert completeness.default_branch == "main"
    assert completeness.counts.population_count == 2
    assert completeness.counts.merged_pr_count == 2
    assert run_log.counts.closed_prs_inspected == 6
    assert run_log.counts.filtered_not_merged == 1
    assert run_log.counts.filtered_wrong_base == 1
    assert run_log.counts.filtered_before_window == 1
    assert run_log.counts.filtered_after_window == 1
    assert len(run_log.api_calls) == 10

    # Export and verify CSV and JSON files
    csv_path = write_population_csv(rows, tmp_path / "population.csv")
    comp_path = write_completeness_json(completeness, tmp_path / "completeness.json")

    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        assert tuple(reader.fieldnames or ()) == M1_CSV_COLUMNS
        csv_rows = list(reader)
        assert len(csv_rows) == 2
        assert csv_rows[0]["number"] == "101"
        assert csv_rows[1]["number"] == "103"

    comp_data = json.loads(comp_path.read_text(encoding="utf-8"))
    assert comp_data["repository"] == "acme/sample-service"
    assert comp_data["counts"]["population_count"] == 2
    assert "api_calls" not in comp_data
    assert "closed_prs_inspected" not in comp_data["counts"]


def test_extract_active_approvals_stale_commit_filtering() -> None:
    """Verify require_latest_commit filters approvals made on an older commit SHA."""
    reviews: list[dict[str, Any]] = [
        {
            "id": 10,
            "user": {"login": "stale-approver"},
            "state": "APPROVED",
            "submitted_at": "2026-03-05T10:00:00Z",
            "commit_id": "old-sha",
        },
        {
            "id": 11,
            "user": {"login": "fresh-approver"},
            "state": "APPROVED",
            "submitted_at": "2026-03-05T11:00:00Z",
            "commit_id": "final-sha",
        },
    ]

    all_active = extract_active_approvals(
        reviews, head_sha="final-sha", require_latest_commit=False
    )
    assert len(all_active) == 2
    assert all_active[0].is_latest_commit is False
    assert all_active[1].is_latest_commit is True

    strict_active = extract_active_approvals(
        reviews, head_sha="final-sha", require_latest_commit=True
    )
    assert len(strict_active) == 1
    assert strict_active[0].approver == "fresh-approver"


def test_compute_final_check_status_variants() -> None:
    """Verify check status aggregation across PENDING, NEUTRAL, and NONE states."""
    assert compute_final_check_status([], {"statuses": []}) == "NONE"

    pending_runs = [
        {
            "id": 1,
            "name": "build",
            "status": "in_progress",
            "conclusion": None,
            "started_at": "2026-03-01T00:00:00Z",
            "app": {"id": 1},
        }
    ]
    assert compute_final_check_status(pending_runs, {"statuses": []}) == "PENDING"

    neutral_runs = [
        {
            "id": 2,
            "name": "optional-lint",
            "status": "completed",
            "conclusion": "skipped",
            "completed_at": "2026-03-01T00:01:00Z",
            "app": {"id": 1},
        }
    ]
    assert compute_final_check_status(neutral_runs, {"statuses": []}) == "NEUTRAL"


def test_github_client_enforces_read_only_and_host_policy() -> None:
    """Verify non-GET methods and non-GitHub URLs are rejected before any network call."""
    client = GitHubClient(
        token="tok",
        transport=lambda url, headers: (200, {}, b"{}"),
    )

    with pytest.raises(ReadOnlyViolationError):
        client.request_json("/repos/acme/sample-service", method="POST")

    with pytest.raises(NetworkPolicyViolationError):
        client.request_json("https://example.com/repos/acme/sample-service")


def test_window_and_slug_validation() -> None:
    """Verify validation of repository slug and date window inputs."""
    assert parse_repo_slug("cli/cli") == ("cli", "cli")
    with pytest.raises(ValueError):
        parse_repo_slug("invalid-slug")

    start_dt, end_dt, start_iso, end_iso = parse_audit_window(
        "2026-03-01", "2026-03-15"
    )
    assert start_iso == "2026-03-01T00:00:00Z"
    assert end_iso == "2026-03-15T23:59:59Z"
    assert start_dt < end_dt

    with pytest.raises(ValueError):
        parse_audit_window("2026-03-16", "2026-03-15")


def test_resolve_github_token_from_env() -> None:
    """Verify GITHUB_TOKEN and GH_TOKEN precedence."""
    assert (
        resolve_github_token({"GITHUB_TOKEN": "tok-primary", "GH_TOKEN": "tok-sec"})
        == "tok-primary"
    )
    assert resolve_github_token({"GH_TOKEN": "tok-sec"}) == "tok-sec"
