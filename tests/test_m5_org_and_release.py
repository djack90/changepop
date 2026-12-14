"""Offline test suite for Milestone 5: Organization scope (--org), repository column, fixture enforcement gate, and pipx wheel packaging."""

from __future__ import annotations

import csv
import json
import sys
import urllib.parse
import zipfile
from pathlib import Path
from typing import Any

import pytest

from changepop.cli import main
from changepop.collector import collect_org_population_and_exceptions, parse_org_name
from changepop.exporter import (
    read_xlsx_sheets,
    verify_all_fixtures,
    verify_manifest_file,
)
from changepop.github_client import GitHubClient
from changepop.models import EXCEPTIONS_CSV_COLUMNS, POPULATION_CSV_COLUMNS


def _build_org_fixture_transport():
    """Build an offline transport for a multi-repo organization ('acme') with 2 active repos and 1 empty repo."""
    org_repos = [
        {
            "name": "beta-web",
            "full_name": "acme/beta-web",
            "default_branch": "main",
            "size": 120,
        },
        {
            "name": "alpha-api",
            "full_name": "acme/alpha-api",
            "default_branch": "main",
            "size": 250,
        },
        {
            "name": "empty-uninitialized",
            "full_name": "acme/empty-uninitialized",
            "default_branch": "",
            "size": 0,
        },
    ]

    alpha_pulls = [
        {
            "number": 10,
            "title": "Add org endpoint (PROJ-10)",
            "html_url": "https://github.com/acme/alpha-api/pull/10",
            "state": "closed",
            "merged_at": "2026-03-05T12:00:00Z",
            "updated_at": "2026-03-05T12:00:00Z",
            "base": {"ref": "main"},
            "head": {"sha": "alpha_sha_10", "ref": "feat/org-endpoint"},
            "merge_commit_sha": "alpha_merge_10",
            "user": {"login": "alice"},
            "labels": [],
        }
    ]
    alpha_pull_10 = {
        **alpha_pulls[0],
        "merged_by": {"login": "bob"},
        "body": "Implements PROJ-10",
    }
    alpha_reviews_10 = [
        {
            "id": 1001,
            "user": {"login": "bob"},
            "state": "APPROVED",
            "submitted_at": "2026-03-05T11:30:00Z",
            "commit_id": "alpha_sha_10",
        }
    ]
    alpha_commits_10 = [
        {
            "sha": "alpha_sha_10",
            "author": {"login": "alice"},
            "commit": {
                "author": {"name": "Alice", "date": "2026-03-05T11:00:00Z"},
                "committer": {"name": "Alice", "date": "2026-03-05T11:00:00Z"},
                "message": "Add org endpoint\n\nCo-Authored-By: Claude <noreply@anthropic.com>",
            },
        }
    ]

    beta_pulls = [
        {
            "number": 20,
            "title": "Self-merged UI tweak",
            "html_url": "https://github.com/acme/beta-web/pull/20",
            "state": "closed",
            "merged_at": "2026-03-06T15:00:00Z",
            "updated_at": "2026-03-06T15:00:00Z",
            "base": {"ref": "main"},
            "head": {"sha": "beta_sha_20", "ref": "fix/ui"},
            "merge_commit_sha": "beta_merge_20",
            "user": {"login": "carol"},
            "labels": [{"name": "emergency"}],
        }
    ]
    beta_pull_20 = {
        **beta_pulls[0],
        "merged_by": {"login": "carol"},
        "body": "Hotfix UI",
    }

    routes: dict[str, Any] = {
        "/orgs/acme/repos": org_repos,
        "/repos/acme/alpha-api/pulls": alpha_pulls,
        "/repos/acme/alpha-api/pulls/10": alpha_pull_10,
        "/repos/acme/alpha-api/pulls/10/reviews": alpha_reviews_10,
        "/repos/acme/alpha-api/pulls/10/commits": alpha_commits_10,
        "/repos/acme/alpha-api/pulls/10/files": [{"filename": "src/api.py"}],
        "/repos/acme/alpha-api/commits/alpha_sha_10/check-runs": {
            "total_count": 1,
            "check_runs": [
                {
                    "id": 1,
                    "name": "ci",
                    "status": "completed",
                    "conclusion": "success",
                    "completed_at": "2026-03-05T11:10:00Z",
                    "app": {"id": 1},
                }
            ],
        },
        "/repos/acme/alpha-api/commits/alpha_sha_10/statuses": [],
        "/repos/acme/alpha-api/commits": [],
        "/repos/acme/alpha-api/activity": [
            {
                "id": 2,
                "before": "alpha_before_10",
                "after": "alpha_merge_10",
                "ref": "refs/heads/main",
                "timestamp": "2026-03-05T12:00:01Z",
                "activity_type": "pr_merge",
                "actor": {"login": "bob"},
            },
            {
                "id": 1,
                "before": "0" * 40,
                "after": "alpha_initial",
                "ref": "refs/heads/main",
                "timestamp": "2026-01-01T00:00:00Z",
                "activity_type": "push",
                "actor": {"login": "alice"},
            },
        ],
        "/repos/acme/beta-web/activity": [],
        "/repos/acme/beta-web/pulls": beta_pulls,
        "/repos/acme/beta-web/pulls/20": beta_pull_20,
        "/repos/acme/beta-web/pulls/20/reviews": [],
        "/repos/acme/beta-web/pulls/20/commits": [
            {
                "sha": "beta_sha_20",
                "author": {"login": "carol"},
                "commit": {
                    "author": {"name": "Carol", "date": "2026-03-06T14:50:00Z"},
                    "committer": {"name": "Carol", "date": "2026-03-06T14:50:00Z"},
                    "message": "Self-merged UI tweak",
                },
            }
        ],
        "/repos/acme/beta-web/pulls/20/files": [{"filename": "src/ui.js"}],
        "/repos/acme/beta-web/commits/beta_sha_20/check-runs": {
            "total_count": 0,
            "check_runs": [],
        },
        "/repos/acme/beta-web/commits/beta_sha_20/statuses": [],
    }

    def transport(
        full_url: str, headers: dict[str, str]
    ) -> tuple[int, dict[str, str], bytes]:
        assert headers.get("Accept") == "application/vnd.github+json"
        parsed = urllib.parse.urlparse(full_url)
        if "/git/ref/" in parsed.path:
            return (
                404,
                {"content-type": "application/json"},
                b'{"message": "Not Found"}',
            )
        if parsed.path == "/repos/acme/beta-web/commits":
            # Simulate HTTP 409 empty git repository or empty commits check
            return (
                409,
                {"content-type": "application/json"},
                b'{"message": "Git Repository is empty."}',
            )
        if parsed.path not in routes:
            raise AssertionError(f"Unmapped org fixture route: {parsed.path}")
        return (
            200,
            {"content-type": "application/json"},
            json.dumps(routes[parsed.path]).encode("utf-8"),
        )

    return transport


def test_m5_org_scope_collects_across_repos_with_repository_column(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify `--org NAME` builds one population across all repos in an org with `repository` column."""
    assert parse_org_name("acme") == "acme"
    with pytest.raises(ValueError, match="Invalid organization identifier"):
        parse_org_name("acme/repo")

    def _patched_init(self, token=None, transport=None, clock=None, rate_limit_mode="wait"):
        self._token = token
        self._transport = _build_org_fixture_transport()
        self._clock = lambda: "2026-04-01T00:00:00Z"
        self.rate_limit_mode = rate_limit_mode
        self.api_calls = []

    monkeypatch.setattr(GitHubClient, "__init__", _patched_init)
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")

    out_dir = tmp_path / "org_pkg"
    exit_code = main(
        [
            "github",
            "--org",
            "acme",
            "--from",
            "2026-03-01",
            "--to",
            "2026-03-15",
            "--sample-size",
            "2",
            "--seed",
            "org-seed-1",
            "-o",
            str(out_dir),
        ]
    )
    assert exit_code == 0

    # Verify population.csv has 'repository' as the first column and rows from both repos
    with (out_dir / "population.csv").open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        assert tuple(reader.fieldnames or ()) == POPULATION_CSV_COLUMNS
        assert reader.fieldnames[0] == "repository"
        pop_rows = list(reader)

    assert len(pop_rows) == 2
    assert [r["repository"] for r in pop_rows] == ["acme/alpha-api", "acme/beta-web"]
    assert pop_rows[0]["number"] == "10"
    assert pop_rows[0]["ai_assisted"].startswith("yes (claude_code_trailer, high confidence: ")
    assert pop_rows[0]["exceptions"] == ""

    assert pop_rows[1]["number"] == "20"
    assert pop_rows[1]["emergency"] == "yes"
    assert "no_approval" in pop_rows[1]["exceptions"]
    assert "self_approved" in pop_rows[1]["exceptions"]

    # Verify exceptions.csv has 'repository' as the first column
    with (out_dir / "exceptions.csv").open("r", encoding="utf-8", newline="") as fh:
        exc_reader = csv.DictReader(fh)
        assert tuple(exc_reader.fieldnames or ()) == EXCEPTIONS_CSV_COLUMNS
        assert exc_reader.fieldnames[0] == "repository"
        exc_rows = list(exc_reader)

    assert len(exc_rows) == 2
    assert all(r["repository"] == "acme/beta-web" for r in exc_rows)

    # Verify XLSX sheets and manifest verification
    sheets = read_xlsx_sheets(out_dir / "changepop.xlsx")
    assert list(sheets.keys()) == [
        "Population",
        "Exceptions",
        "Completeness",
        "Sample",
        "Methodology",
    ]
    assert sheets["Population"][0][0] == "repository"
    assert sheets["Exceptions"][0][0] == "repository"
    assert sheets["Sample"][0][0] == "repository"

    ok, _msgs = verify_manifest_file(out_dir / "manifest.json")
    assert ok is True


def test_m5_ci_fails_when_rule_or_detector_added_without_fixtures(
    tmp_path: Path,
) -> None:
    """Verify verify_all_fixtures passes on current repo and fails if any rule or detector lacks fixtures."""
    # Baseline repo passes
    verify_all_fixtures()

    # Adding a rule without fixtures must fail
    custom_rules_dir = tmp_path / "rules"
    custom_rules_dir.mkdir(parents=True)
    (custom_rules_dir / "untested_rule.yaml").write_text(
        """
id: untested_rule
title: Untested rule without fixtures
controls:
  - SOC2:CC8.1
when:
  valid_approval_count: 0
explain: "Change {number} failed."
""",
        encoding="utf-8",
    )

    with pytest.raises(FileNotFoundError, match="untested_rule.*missing positive fixture"):
        verify_all_fixtures(rules_dir=custom_rules_dir)

    # Create positive fixture only -> must still fail on missing negative fixture
    fake_rules_fix = tmp_path / "rules_fixtures"
    (fake_rules_fix / "untested_rule").mkdir(parents=True)
    (fake_rules_fix / "untested_rule" / "positive.json").write_text("{}", encoding="utf-8")

    with pytest.raises(FileNotFoundError, match="untested_rule.*missing negative fixture"):
        verify_all_fixtures(
            rules_dir=custom_rules_dir, rules_fixtures_dir=fake_rules_fix
        )

    # Adding a detector without fixtures must fail
    custom_det_dir = tmp_path / "detectors"
    custom_det_dir.mkdir(parents=True)
    (custom_det_dir / "untested_detector.yaml").write_text(
        """
id: untested_detector
pattern:
  type: branch_prefix
  prefixes:
    - "ai-bot/"
confidence: high
source: "https://example.com/docs"
""",
        encoding="utf-8",
    )

    with pytest.raises(
        FileNotFoundError, match="untested_detector.*missing positive fixture"
    ):
        verify_all_fixtures(detectors_dir=custom_det_dir)


def test_m5_build_wheel_bundles_code_rules_detectors_and_license(
    tmp_path: Path,
) -> None:
    """Verify PEP 517 build_wheel packages changepop, rules/*.yaml, detectors/ai/*.yaml, and LICENSE for pipx."""
    repo_root = Path(__file__).resolve().parent.parent
    backend_dir = str(repo_root / "_build_backend")
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)

    import backend as pep517_backend

    wheel_name = pep517_backend.build_wheel(str(tmp_path))
    wheel_path = tmp_path / wheel_name
    assert wheel_path.is_file()

    with zipfile.ZipFile(wheel_path, "r") as zf:
        names = set(zf.namelist())

    assert "changepop/__init__.py" in names
    assert "changepop/cli.py" in names
    assert "changepop/rules/no_approval.yaml" in names
    assert "changepop/rules/no_review_ai_assisted.yaml" in names
    assert "changepop/detectors/ai/copilot_trailer.yaml" in names
    assert "changepop/detectors/ai/git_ai_notes.yaml" in names
    assert "changepop-0.1.0.dist-info/entry_points.txt" in names
    assert "changepop-0.1.0.dist-info/LICENSE" in names
