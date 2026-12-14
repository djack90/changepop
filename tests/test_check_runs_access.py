"""Check runs the token may not read (fine-grained tokens on private repositories).

Required behavior: the run does not stop and needs no write-scope token. Affected rows get
final_check_status 'unknown (check runs not readable with this token)', commit statuses are
still used where readable, Completeness and Methodology say so, and the population and
exceptions stay complete because no built-in rule reads that column.
"""

from __future__ import annotations

import csv
import json
import shutil
import urllib.parse
from pathlib import Path
from typing import Any

import pytest

import changepop.cli as cli
from changepop.cli import main
from changepop.github_client import GitHubClient, GitHubClientError, RateLimitError
from changepop.models import CHECK_RUNS_NOT_READABLE_STATUS
from changepop.rules import load_rules, rule_referenced_fields
from test_rate_limits import LOCAL_NOW, REPO_ROOT, _routes, primary_limit

# What GitHub returns when a token lacks a permission for an endpoint.
FORBIDDEN_BODY = (
    '{"message":"Resource not accessible by personal access token",'
    '"documentation_url":"https://docs.github.com/rest/checks/runs#list-check-runs-for-a-git-reference","status":"403"}'
)


def forbidden(url: str) -> GitHubClientError:
    return GitHubClientError(f"GitHub API HTTP 403 for {url}: {FORBIDDEN_BODY}", 403,
                             {"X-RateLimit-Remaining": "4990", "X-Accepted-GitHub-Permissions": "checks=read"})


def _status(state: str, created: str, context: str) -> dict[str, Any]:
    return {"id": abs(hash((state, created, context))) % 10**9, "state": state, "context": context,
            "created_at": created, "updated_at": created}


def _routes_with_statuses() -> dict[str, Any]:
    """The PR's commit has a passing status; the direct push's commit has a failing one."""
    routes = _routes()
    routes["/repos/acme/land/commits/h7/statuses"] = [_status("success", "2026-05-10T09:30:00Z", "ci/jenkins")]
    routes["/repos/acme/land/commits/push2/statuses"] = [_status("failure", "2026-05-15T09:00:00Z", "ci/jenkins")]
    return routes


class Transport:
    """Offline GitHub. Check runs can be made unreadable (403) per call; every other route is served."""

    def __init__(self, routes: dict[str, Any], refuse_check_runs: bool) -> None:
        self.routes = routes
        self.refuse_check_runs = refuse_check_runs

    def __call__(self, full_url: str, headers: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
        path = urllib.parse.urlparse(full_url).path
        if self.refuse_check_runs and path.endswith("/check-runs"):
            raise forbidden(full_url)
        if "/git/ref/" in path:
            return 404, {}, b'{"message": "Not Found"}'
        if path not in self.routes:
            raise AssertionError(f"Unmapped route {path}")
        return 200, {}, json.dumps(self.routes[path]).encode("utf-8")


def _run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, routes: dict[str, Any],
         refuse_check_runs: bool, extra: list[str] | None = None) -> Path:
    def make_client(token: str | None = None, rate_limit_mode: str = "wait") -> GitHubClient:
        client = GitHubClient(token=token, transport=Transport(routes, refuse_check_runs),
                              clock=lambda: "2026-07-01T00:00:00Z", rate_limit_mode=rate_limit_mode)
        client._sleep = lambda seconds: pytest.fail("no rate-limit wait expected")
        return client

    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    monkeypatch.chdir(REPO_ROOT)
    monkeypatch.setattr(cli, "GitHubClient", make_client)
    out = tmp_path / name
    assert main(["github", "--repo", "acme/land", "--from", "2026-05-01", "--to", "2026-05-31", "-o", str(out), *(extra or [])]) == 0
    assert main(["verify", str(out)]) == 0
    return out


def _rows(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def test_unreadable_check_runs_do_not_stop_the_run_and_are_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    readable = _run(tmp_path, monkeypatch, "readable", _routes_with_statuses(), refuse_check_runs=False)
    refused = _run(tmp_path, monkeypatch, "refused", _routes_with_statuses(), refuse_check_runs=True)

    status_by_change = lambda out: {r["change_type"]: r["final_check_status"] for r in _rows(out / "population.csv")}
    assert status_by_change(readable) == {"pull_request": "SUCCESS", "direct_push": "FAILURE"}
    # A passing status cannot stand in for unread check runs; a failed status decides the result anyway.
    assert status_by_change(refused) == {"pull_request": CHECK_RUNS_NOT_READABLE_STATUS, "direct_push": "FAILURE"}

    # Same population apart from that one column, and the same exceptions, byte for byte.
    strip = lambda rows: [{k: v for k, v in r.items() if k != "final_check_status"} for r in rows]
    assert strip(_rows(refused / "population.csv")) == strip(_rows(readable / "population.csv"))
    assert (refused / "exceptions.csv").read_bytes() == (readable / "exceptions.csv").read_bytes()
    assert _rows(refused / "exceptions.csv"), "the direct push must still be flagged"

    completeness = json.loads((refused / "completeness.json").read_text(encoding="utf-8"))
    assert completeness["counts"]["check_runs_not_readable_count"] == 2
    assert completeness["check_runs_not_readable"] == {"acme/land": 2}
    limit = {lim["key"]: lim["description"] for lim in completeness["limits"]}["check_runs_access"]
    assert CHECK_RUNS_NOT_READABLE_STATUS in limit and "FAILURE" in limit
    assert any(r["section"] == "check_runs_not_readable" and r["key"] == "acme/land" and r["value"] == "2"
               for r in _rows(refused / "completeness.csv"))
    readable_completeness = json.loads((readable / "completeness.json").read_text(encoding="utf-8"))
    assert readable_completeness["counts"]["check_runs_not_readable_count"] == 0
    assert readable_completeness["check_runs_not_readable"] == {}

    methodology = {r["section"]: r["content"] for r in _rows(refused / "methodology.csv")}
    assert "2 change(s) had check runs the token could not read (acme/land: 2)" in methodology["check_status"]
    assert CHECK_RUNS_NOT_READABLE_STATUS in methodology["pbc_response"]
    readable_methodology = {r["section"]: r["content"] for r in _rows(readable / "methodology.csv")}
    assert "could read the check runs of every change" in readable_methodology["check_status"]
    assert CHECK_RUNS_NOT_READABLE_STATUS not in readable_methodology["pbc_response"]


def test_readable_commit_without_checks_is_still_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = _run(tmp_path, monkeypatch, "plain", _routes(), refuse_check_runs=False)
    assert {r["final_check_status"] for r in _rows(out / "population.csv")} == {"NONE"}


def test_a_refusal_on_a_later_page_is_unreadable_not_a_partial_list() -> None:
    page1 = {"total_count": 150, "check_runs": [{"id": i, "name": f"job{i}", "status": "completed",
                                                 "conclusion": "success"} for i in range(100)]}

    def transport(full_url: str, headers: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
        if "page=2" in full_url:
            raise forbidden(full_url)
        return 200, {}, json.dumps(page1).encode("utf-8")

    client = GitHubClient(token="t", transport=transport)
    assert client.list_commit_check_runs("acme", "land", "h7") is None


def test_a_rate_limit_on_check_runs_is_still_a_rate_limit() -> None:
    """Only a permission refusal degrades; a rate-limited 403 must never read as 'not readable'."""

    def transport(full_url: str, headers: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
        raise primary_limit(full_url)

    client = GitHubClient(token="t", transport=transport, rate_limit_mode="stop")
    client._epoch = lambda: LOCAL_NOW
    with pytest.raises(RateLimitError):
        client.list_commit_check_runs("acme", "land", "h7")


def test_no_shipped_rule_reads_final_check_status() -> None:
    rules = load_rules(REPO_ROOT / "rules")
    assert rules
    for rule in rules:
        assert "final_check_status" not in rule_referenced_fields(rule), rule.id


def test_methodology_warns_when_a_loaded_rule_reads_final_check_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rules_dir = tmp_path / "rules"
    shutil.copytree(REPO_ROOT / "rules", rules_dir)
    (rules_dir / "checks_not_green.yaml").write_text(
        "id: checks_not_green\n"
        "title: Checks were not green\n"
        "controls:\n  - SOC2:CC8.1\n"
        "when:\n  final_check_status:\n    not_equals: SUCCESS\n"
        "explain: \"{url} ended with checks {final_check_status}.\"\n",
        encoding="utf-8",
    )
    out = _run(tmp_path, monkeypatch, "custom", _routes_with_statuses(), refuse_check_runs=True,
               extra=["--rules-dir", str(rules_dir)])
    check_status = {r["section"]: r["content"] for r in _rows(out / "methodology.csv")}["check_status"]
    assert "Exception rule(s) checks_not_green read final_check_status" in check_status
    assert "population and exceptions are unaffected" not in check_status
