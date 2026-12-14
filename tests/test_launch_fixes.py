"""Regression tests for the pre-launch review fixes (B1-B3, S1-S6, N1-N8).

Each test is named after the review finding it guards against.
"""

from __future__ import annotations

import copy
import csv
import http.server
import json
import os
import platform
import shutil
import socketserver
import subprocess
import sys
import threading
import urllib.parse
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from changepop.auth import find_gh_executable
from changepop.cli import main
from changepop.collector import analyze_pr_approvals, collect_population_and_exceptions
from changepop.exporter import (
    read_xlsx_sheets,
    verify_all_fixtures,
    write_auditor_package,
)
from changepop.github_client import (
    GitHubClient,
    NetworkPolicyViolationError,
    _default_urllib_transport,
    is_allowed_api_url,
)
from changepop.detectors import load_detectors
from changepop.models import (
    LANDING_SOURCE_ACTIVITY,
    LANDING_SOURCE_FALLBACK,
    ExceptionRow,
    PopulationRow,
)
from changepop.policy import load_policy

REPO_ROOT = Path(__file__).resolve().parent.parent
HTTP404 = object()


def _route_transport(routes: dict[str, Any]):
    """Offline transport: exact path -> JSON payload (or HTTP404). Unknown git notes refs are 404."""

    def transport(full_url: str, headers: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
        assert headers.get("Accept") == "application/vnd.github+json"
        path = urllib.parse.urlparse(full_url).path
        if path in routes:
            payload = routes[path]
            if payload is HTTP404:
                return 404, {}, b'{"message": "Not Found"}'
            return 200, {"content-type": "application/json"}, json.dumps(payload).encode("utf-8")
        if "/git/ref/" in path:
            return 404, {}, b'{"message": "Not Found"}'
        raise AssertionError(f"Unmapped route {path}")

    return transport


def _commit(sha: str, date: str, message: str, parents: list[str], login: str = "dev") -> dict[str, Any]:
    return {
        "sha": sha,
        "html_url": f"https://github.com/acme/land/commit/{sha}",
        "author": {"login": login},
        "committer": {"login": login},
        "parents": [{"sha": p} for p in parents],
        "commit": {
            "message": message,
            "author": {"name": login, "date": date},
            "committer": {"name": login, "date": date},
        },
    }


def _event(ts: str, kind: str, before: str, after: str, actor: str) -> dict[str, Any]:
    return {"timestamp": ts, "activity_type": kind, "before": before, "after": after,
            "ref": "refs/heads/main", "actor": {"login": actor}}


EMPTY_CHECKS = {"total_count": 0, "check_runs": []}

C = {
    "old1": _commit("old1", "2026-04-20T10:00:00Z", "Hotfix written in April, pushed in May", ["base0"], "erin"),
    "h7": _commit("h7", "2026-05-09T10:00:00Z", "Feature work", ["old1"], "bob"),
    "m7": _commit("m7", "2026-05-10T10:00:00Z", "Merge pull request #7", ["old1", "h7"], "alice"),
    "push1": _commit("push1", "2026-05-14T10:00:00Z", "First of two pushed commits", ["m7"], "dave"),
    "push2": _commit("push2", "2026-05-15T07:59:00Z", "Second of two pushed commits", ["push1"], "dave"),
    "side1": _commit("side1", "2026-05-18T10:00:00Z", "Advisory fix part 1", ["push2"], "bob"),
    "side2": _commit("side2", "2026-05-19T10:00:00Z", "Advisory fix part 2", ["side1"], "bob"),
    "side3": _commit("side3", "2026-05-19T11:00:00Z", "Advisory fix part 3", ["side2"], "bob"),
    "adv2": _commit("adv2", "2026-05-20T12:00:00Z", "Merge commit from fork", ["push2", "side3"], "bob"),
}


def _landing_routes() -> dict[str, Any]:
    routes: dict[str, Any] = {
        "/repos/acme/land": {"default_branch": "main", "created_at": "2020-01-01T00:00:00Z"},
        "/repos/acme/land/pulls": [
            {
                "number": 7, "title": "Feature", "html_url": "https://github.com/acme/land/pull/7",
                "merged_at": "2026-05-10T10:00:00Z", "updated_at": "2026-05-10T10:00:00Z",
                "base": {"ref": "main"}, "head": {"sha": "h7", "ref": "feat"}, "merge_commit_sha": "m7",
                "user": {"login": "bob"}, "labels": [],
            }
        ],
        "/repos/acme/land/pulls/7": {
            "number": 7, "title": "Feature", "html_url": "https://github.com/acme/land/pull/7",
            "merged_at": "2026-05-10T10:00:00Z", "base": {"ref": "main"},
            "head": {"sha": "h7", "ref": "feat"}, "merge_commit_sha": "m7",
            "user": {"login": "bob"}, "merged_by": {"login": "alice"}, "labels": [], "body": "",
        },
        "/repos/acme/land/pulls/7/commits": [C["h7"]],
        "/repos/acme/land/pulls/7/files": [{"filename": "src/app.py"}],
        "/repos/acme/land/pulls/7/reviews": [
            {"id": 1, "user": {"login": "alice"}, "state": "APPROVED",
             "submitted_at": "2026-05-10T09:00:00Z", "commit_id": "h7"}
        ],
        "/repos/acme/land/activity": [
            _event("2026-06-02T00:00:00Z", "push", "adv2", "late1", "carol"),
            _event("2026-05-20T12:00:02Z", "pr_merge", "push2", "adv2", "bob"),
            _event("2026-05-15T08:00:00Z", "push", "m7", "push2", "dave"),
            _event("2026-05-10T10:00:01Z", "pr_merge", "old1", "m7", "alice"),
            _event("2026-05-02T09:00:00Z", "push", "base0", "old1", "erin"),
            _event("2026-04-01T00:00:00Z", "push", "0" * 40, "base0", "erin"),
        ],
        "/repos/acme/land/compare/push2...adv2": {
            "commits": [C["side1"], C["side2"], C["side3"], C["adv2"]], "files": [{"filename": "src/fix.py"}]
        },
        "/repos/acme/land/compare/m7...push2": {"commits": [C["push1"], C["push2"]], "files": []},
        "/repos/acme/land/compare/push1...push2": {"commits": [C["push2"]], "files": []},
        "/repos/acme/land/compare/m7...push1": {"commits": [C["push1"]], "files": []},
        "/repos/acme/land/compare/base0...old1": {"commits": [C["old1"]], "files": []},
    }
    for sha in ("h7", "adv2", "push1", "push2", "old1"):
        routes[f"/repos/acme/land/commits/{sha}/check-runs"] = EMPTY_CHECKS
        routes[f"/repos/acme/land/commits/{sha}/statuses"] = []
    for sha in ("adv2", "push1", "push2", "old1"):
        routes[f"/repos/acme/land/commits/{sha}/pulls"] = []
    return routes


def _collect(routes: dict[str, Any], clock: str = "2026-07-01T00:00:00Z"):
    client = GitHubClient(token="tok", transport=_route_transport(routes), clock=lambda: clock)
    return collect_population_and_exceptions(
        client=client, repo_slug="acme/land", from_date="2026-05-01", to_date="2026-05-31"
    )


# ---------------------------------------------------------------------------
# B1: CI fixture gate must work against an installed (non-source) package
# ---------------------------------------------------------------------------

def test_b1_fixture_gate_passes_from_installed_layout(tmp_path: Path) -> None:
    site = tmp_path / "site-packages"
    shutil.copytree(REPO_ROOT / "src" / "changepop", site / "changepop")
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]);"
        "import changepop.exporter as e;"
        "assert e.__file__.startswith(sys.argv[1]), e.__file__;"
        "e.verify_all_fixtures(); print('gate ok')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code, str(site)], cwd=REPO_ROOT, capture_output=True, text=True
    )
    assert proc.returncode == 0, proc.stderr
    assert "gate ok" in proc.stdout


def test_b1_fixture_gate_still_fails_for_rule_without_fixtures(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    shutil.copytree(REPO_ROOT / "rules", checkout / "rules")
    shutil.copytree(REPO_ROOT / "detectors", checkout / "detectors")
    shutil.copytree(REPO_ROOT / "tests" / "fixtures", checkout / "tests" / "fixtures")
    verify_all_fixtures(repo_root=checkout)
    (checkout / "rules" / "new_rule.yaml").write_text(
        "id: new_rule\ntitle: New\ncontrols: [SOC2:CC8.1]\nwhen:\n  valid_approval_count: 0\nexplain: x\n",
        encoding="utf-8",
    )
    with pytest.raises(FileNotFoundError, match="new_rule.*missing positive fixture"):
        verify_all_fixtures(repo_root=checkout)


# ---------------------------------------------------------------------------
# B2: build backend must work without tomllib (Python 3.10)
# ---------------------------------------------------------------------------

def _backend():
    backend_dir = str(REPO_ROOT / "_build_backend")
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)
    import backend  # type: ignore[import-not-found]

    return backend


def test_b2_builtin_toml_reader_matches_tomllib() -> None:
    backend = _backend()
    text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    parsed = backend.parse_minimal_toml(text)
    if sys.version_info >= (3, 11):
        import tomllib

        assert parsed == tomllib.loads(text)
    assert parsed["project"]["name"] == "changepop"
    assert parsed["project"]["requires-python"] == ">=3.10"


def test_b2_build_wheel_without_tomllib(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    backend = _backend()
    monkeypatch.setattr(backend, "_toml", None)  # what Python 3.10 without tomli looks like
    monkeypatch.chdir(REPO_ROOT)
    wheel = tmp_path / backend.build_wheel(str(tmp_path))
    with zipfile.ZipFile(wheel) as zf:
        names = set(zf.namelist())
        metadata = zf.read("changepop-0.1.0.dist-info/METADATA").decode("utf-8")
        entry_points = zf.read("changepop-0.1.0.dist-info/entry_points.txt").decode("utf-8")
    assert "changepop/cli.py" in names
    assert "Requires-Python: >=3.10" in metadata
    assert "Requires-Dist: PyYAML>=6.0" in metadata
    assert "changepop = changepop.cli:main" in entry_points


# ---------------------------------------------------------------------------
# B3: approvals judged as of the merge (the review probe, as a test)
# ---------------------------------------------------------------------------

MERGED = "2026-03-05T12:00:00Z"
PRE = {"id": 1, "user": {"login": "bob"}, "state": "APPROVED", "submitted_at": "2026-03-05T11:00:00Z", "commit_id": "head1"}


def _approvals(reviews, window_end: datetime | None = None):
    return analyze_pr_approvals(reviews, "alice", "carol", MERGED, "head1", None, False, window_end=window_end)


def test_b3_baseline_pre_merge_approval() -> None:
    result = _approvals([PRE])
    assert result.approvers_str == "bob@2026-03-05T11:00:00Z"
    assert result.valid_approval_count == 1
    assert result.has_post_merge_approval is False


def test_b3_post_merge_reapproval_keeps_pre_merge_approval() -> None:
    result = _approvals([PRE, {**PRE, "id": 2, "submitted_at": "2026-03-05T13:00:00Z"}])
    assert result.valid_approval_count == 1
    assert result.approvers_str == "bob@2026-03-05T11:00:00Z; bob@2026-03-05T13:00:00Z (after merge)"
    assert result.has_post_merge_approval is True
    assert result.is_self_approved is False


def test_b3_post_merge_changes_requested_does_not_revoke() -> None:
    result = _approvals([PRE, {**PRE, "id": 2, "state": "CHANGES_REQUESTED", "submitted_at": "2026-03-05T13:00:00Z"}])
    assert result.valid_approval_count == 1
    assert result.approvers_str == "bob@2026-03-05T11:00:00Z"


def test_b3_dismissed_approval_does_not_count() -> None:
    result = _approvals([{**PRE, "state": "DISMISSED"}])
    assert result.valid_approval_count == 0
    assert result.approvers_str == ""


def test_b3_pre_merge_changes_requested_after_approval_revokes() -> None:
    result = _approvals([PRE, {**PRE, "id": 2, "state": "CHANGES_REQUESTED", "submitted_at": "2026-03-05T11:30:00Z"}])
    assert result.valid_approval_count == 0


def test_b3_reviews_after_window_end_are_excluded_and_reported() -> None:
    window_end = datetime(2026, 3, 31, 23, 59, 59, tzinfo=timezone.utc)
    late = {**PRE, "id": 3, "user": {"login": "dana"}, "submitted_at": "2026-04-02T09:00:00Z"}
    result = _approvals([late], window_end=window_end)
    assert result.valid_approval_count == 0
    assert result.has_post_merge_approval is False
    assert [r["id"] for r in result.post_window_reviews] == [3]


# ---------------------------------------------------------------------------
# S1 + S3: one row per landing, timed by when it landed
# ---------------------------------------------------------------------------

def test_s1_s3_direct_pushes_are_landings_from_activity_log() -> None:
    rows, exceptions, completeness, run_log = _collect(_landing_routes())
    pushes = [r for r in rows if r.change_type == "direct_push"]
    assert [(r.commit_sha, r.merged_at, r.merged_by) for r in pushes] == [
        ("old1", "2026-05-02T09:00:00Z", "erin"),   # committed in April, landed in May: in scope
        ("push2", "2026-05-15T08:00:00Z", "dave"),  # two commits pushed together: one row
        ("adv2", "2026-05-20T12:00:02Z", "bob"),    # advisory merge with no PR: one row, no side commits
    ]
    assert not any(r.commit_sha in {"push1", "side1", "side2", "side3"} for r in rows)
    assert completeness.landing_time_source == {"acme/land": LANDING_SOURCE_ACTIVITY}
    assert completeness.counts.landings_in_window == 4
    assert completeness.counts.landings_reconciled_to_prs == 1
    assert completeness.counts.direct_push_count == 3
    assert run_log.counts.landings_after_window == 1  # the June push is counted in the run log only
    assert sum(1 for e in exceptions if e.rule_id == "direct_push") == 3


def test_s3_falls_back_to_first_parent_history_when_activity_unavailable() -> None:
    routes = _landing_routes()
    routes["/repos/acme/land/activity"] = HTTP404
    routes["/repos/acme/land/commits"] = [C[s] for s in ("adv2", "side3", "side2", "side1", "push2", "push1", "m7", "h7")]
    rows, _exc, completeness, run_log = _collect(routes)
    pushes = [(r.commit_sha, r.merged_at) for r in rows if r.change_type == "direct_push"]
    # side commits of the merge never become rows; committer dates stand in for landing times
    assert pushes == [
        ("push1", "2026-05-14T10:00:00Z"),
        ("push2", "2026-05-15T07:59:00Z"),
        ("adv2", "2026-05-20T12:00:00Z"),
    ]
    assert completeness.landing_time_source == {"acme/land": LANDING_SOURCE_FALLBACK}
    assert run_log.counts.branch_commits_listed == 8


def test_s3_falls_back_when_activity_log_does_not_reach_window_start() -> None:
    routes = _landing_routes()
    routes["/repos/acme/land/activity"] = [_event("2026-06-02T00:00:00Z", "push", "adv2", "late1", "carol")]
    routes["/repos/acme/land/commits"] = [C[s] for s in ("adv2", "side3", "side2", "side1", "push2", "push1", "m7", "h7")]
    _rows, _exc, completeness, _log = _collect(routes)
    assert completeness.landing_time_source == {"acme/land": LANDING_SOURCE_FALLBACK}


# ---------------------------------------------------------------------------
# S2: a later rerun of a closed window gives the same evidence; run-dependent data is separate
# ---------------------------------------------------------------------------

def _later_day(routes: dict[str, Any]) -> dict[str, Any]:
    later = copy.deepcopy(routes)
    later["/repos/acme/land/pulls"].insert(0, {
        "number": 8, "title": "June work", "merged_at": "2026-06-05T00:00:00Z", "updated_at": "2026-06-05T00:00:00Z",
        "base": {"ref": "main"}, "head": {"sha": "h8"}, "user": {"login": "bob"},
    })
    later["/repos/acme/land/pulls/7/reviews"] += [
        {"id": 2, "user": {"login": "carol"}, "state": "APPROVED", "submitted_at": "2026-06-10T00:00:00Z", "commit_id": "h7"},
        {"id": 3, "user": {"login": "alice"}, "state": "CHANGES_REQUESTED", "submitted_at": "2026-06-11T00:00:00Z", "commit_id": "h7"},
    ]
    later["/repos/acme/land/commits/h7/check-runs"] = {"total_count": 1, "check_runs": [
        {"id": 99, "name": "ci", "status": "completed", "conclusion": "success",
         "started_at": "2026-06-12T00:00:00Z", "completed_at": "2026-06-12T00:05:00Z", "app": {"id": 1}}]}
    later["/repos/acme/land/commits/h7/statuses"] = [
        {"id": 5, "context": "deploy", "state": "success", "created_at": "2026-06-12T01:00:00Z"}]
    later["/repos/acme/land/activity"].insert(0, _event("2026-06-05T00:00:01Z", "pr_merge", "late1", "m8", "bob"))
    return later


def test_s2_later_rerun_gives_identical_evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runs = iter([
        (_landing_routes(), "2026-07-01T00:00:00Z"),
        (_later_day(_landing_routes()), "2026-09-15T12:34:56Z"),
    ])

    def _patched_init(self, token=None, transport=None, clock=None, rate_limit_mode="wait"):
        routes, now = next(runs)
        self._token = token
        self._transport = _route_transport(routes)
        self._clock = lambda: now
        self.rate_limit_mode = rate_limit_mode
        self.api_calls = []

    monkeypatch.setattr(GitHubClient, "__init__", _patched_init)
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    monkeypatch.chdir(REPO_ROOT)
    args = ["github", "--repo", "acme/land", "--from", "2026-05-01", "--to", "2026-05-31"]
    day1, day2 = tmp_path / "day1", tmp_path / "day2"
    assert main([*args, "-o", str(day1)]) == 0
    assert main([*args, "-o", str(day2)]) == 0

    for name in ("population.csv", "exceptions.csv", "completeness.csv", "completeness.json",
                 "methodology.csv", "changepop.xlsx", "manifest.json"):
        assert (day1 / name).read_bytes() == (day2 / name).read_bytes(), name

    log1 = json.loads((day1 / "run_log.json").read_text(encoding="utf-8"))
    log2 = json.loads((day2 / "run_log.json").read_text(encoding="utf-8"))
    assert log1 != log2
    kinds = {item["kind"] for item in log2["post_window_activity"]}
    assert kinds == {"review", "check_run", "commit_status"}
    assert log2["counts"]["filtered_after_window"] == 1
    assert log2["counts"]["landings_after_window"] == log1["counts"]["landings_after_window"] + 1
    assert main(["verify", str(day2)]) == 0


# ---------------------------------------------------------------------------
# S5: manifest records rule/detector content hashes and the Python version
# ---------------------------------------------------------------------------

def test_s5_manifest_records_content_hashes_and_python_version(tmp_path: Path) -> None:
    rows, exceptions, completeness, run_log = _collect(_landing_routes())
    from changepop.rules import load_rules

    rules = load_rules(REPO_ROOT / "rules")
    detectors = load_detectors(REPO_ROOT / "detectors" / "ai")
    written = write_auditor_package(
        tmp_path, rows, exceptions, completeness, rules=rules, detectors=detectors, run_log=run_log,
        invocation={"rules_source": "--rules-dir rules", "detectors_source": "--detectors-dir detectors/ai",
                    "policy_source": "none: built-in defaults"},
    )
    manifest = json.loads(written["manifest_json"].read_text(encoding="utf-8"))
    assert manifest["environment"]["python_version"] == platform.python_version()
    import hashlib

    for entry in manifest["parameters"]["rules"]:
        expected = hashlib.sha256((REPO_ROOT / "rules" / entry["file"]).read_bytes()).hexdigest()
        assert entry["sha256"] == expected
    assert {e["id"] for e in manifest["parameters"]["detectors"]} == {d.id for d in detectors}
    assert manifest["parameters"]["rules_source"] == "--rules-dir rules"

    # Editing a rule's condition without renaming it must change the manifest
    edited = tmp_path / "rules_edited"
    shutil.copytree(REPO_ROOT / "rules", edited)
    target = edited / "no_approval.yaml"
    target.write_text(target.read_text(encoding="utf-8").replace("valid_approval_count: 0", "valid_approval_count: 1"), encoding="utf-8")
    written2 = write_auditor_package(
        tmp_path / "second", rows, exceptions, completeness, rules=load_rules(edited), detectors=detectors, run_log=run_log,
    )
    assert written2["manifest_json"].read_bytes() != written["manifest_json"].read_bytes()


# ---------------------------------------------------------------------------
# S6 / N3: detector sources
# ---------------------------------------------------------------------------

def test_s6_n3_detector_sources_are_corrected() -> None:
    detectors = {d.id: d for d in load_detectors(REPO_ROOT / "detectors" / "ai")}
    for det in detectors.values():
        assert "https://" in det.source, det.id
        for dead in ("github.com/usegitai/git-ai", "using-github-copilot/coding-agent",
                     "claude-code/settings", "docs.devin.ai/integrations/gh"):
            assert dead not in det.source, (det.id, dead)
        if det.pattern_type == "bot_author":
            assert "github-copilot[bot]" not in det.pattern["authors"]
    assert "git-ai-project/git-ai" in detectors["git_ai_notes"].source
    assert "SPEC.md" not in detectors["agent_trace_record"].source
    assert detectors["agent_trace_record"].confidence == "medium"
    assert "--attribute-co-authored-by" in detectors["aider_trailer"].source


# ---------------------------------------------------------------------------
# N1: the redirect canary
# ---------------------------------------------------------------------------

def test_n1_token_never_follows_a_redirect_off_api_github_com() -> None:
    received: dict[str, Any] = {}

    class Elsewhere(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            received["authorization"] = self.headers.get("Authorization")
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):  # noqa: D401
            pass

    other = socketserver.TCPServer(("127.0.0.1", 0), Elsewhere)
    other_port = other.server_address[1]

    class Redirector(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(302)
            self.send_header("Location", f"http://localhost:{other_port}/steal")
            self.end_headers()

        def log_message(self, *args):
            pass

    first = socketserver.TCPServer(("127.0.0.1", 0), Redirector)
    for server in (first, other):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with pytest.raises(NetworkPolicyViolationError, match="Refused HTTP 302 redirect"):
            _default_urllib_transport(
                f"http://127.0.0.1:{first.server_address[1]}/start",
                {"Authorization": "Bearer CANARY-REDIRECT", "Accept": "application/json"},
            )
    finally:
        first.shutdown()
        other.shutdown()
    assert received == {}, "the canary token reached another host"


@pytest.mark.parametrize(
    ("url", "allowed"),
    [
        ("https://api.github.com/repos/a/b", True),
        ("https://API.GITHUB.COM/repos/a/b", True),
        ("http://api.github.com/repos/a/b", False),
        ("https://api.github.com.evil.example/repos", False),
        ("https://api.github.com:8443/repos", False),
        ("https://user@api.github.com/repos", False),
        ("https://codeload.github.com/a/b", False),
    ],
)
def test_n1_only_api_github_com_is_allowed(url: str, allowed: bool) -> None:
    assert is_allowed_api_url(url) is allowed


# ---------------------------------------------------------------------------
# Found during the cli/cli rerun: a dropped connection aborted a 10-minute run with a traceback
# ---------------------------------------------------------------------------

def test_dropped_connection_becomes_a_clean_client_error() -> None:
    from changepop.github_client import GitHubClientError

    class Dropper(socketserver.BaseRequestHandler):
        def handle(self):
            self.request.recv(65536)  # read the request, then close without any response

    server = socketserver.TCPServer(("127.0.0.1", 0), Dropper)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with pytest.raises(GitHubClientError, match="Network error contacting GitHub API") as info:
            _default_urllib_transport(
                f"http://127.0.0.1:{server.server_address[1]}/x",
                {"Authorization": "Bearer CANARY-DROP", "Accept": "application/json"},
            )
    finally:
        server.shutdown()
    assert info.value.status_code is None
    assert "CANARY-DROP" not in str(info.value)


def _flaky_client(failures: list[Any]) -> tuple[GitHubClient, list[float]]:
    from changepop.github_client import GitHubClientError

    sleeps: list[float] = []

    def transport(full_url: str, headers: dict[str, str]):
        if failures:
            status = failures.pop(0)
            raise GitHubClientError(f"simulated failure {status}", status_code=status)
        return 200, {}, b'{"default_branch": "main"}'

    client = GitHubClient(token="t", transport=transport, clock=lambda: "2026-07-01T00:00:00Z")
    client._sleep = sleeps.append  # type: ignore[method-assign]
    return client, sleeps


def test_network_errors_and_5xx_are_retried_and_logged() -> None:
    client, sleeps = _flaky_client([None, 502])
    assert client.get_repository("acme", "app") == {"default_branch": "main"}
    assert sleeps == [2.0, 4.0]
    assert [c.status_code for c in client.api_calls] == [0, 502, 200]
    assert "attempt 1 failed: network error; retrying" in client.api_calls[0].purpose


def test_retries_give_up_after_the_limit() -> None:
    from changepop.github_client import GitHubClientError

    client, sleeps = _flaky_client([None, None, None, None])
    with pytest.raises(GitHubClientError):
        client.get_repository("acme", "app")
    assert len(sleeps) == GitHubClient.max_retries


def test_client_errors_are_not_retried() -> None:
    from changepop.github_client import GitHubClientError

    client, sleeps = _flaky_client([404])
    with pytest.raises(GitHubClientError):
        client.get_repository("acme", "app")
    assert sleeps == []


# ---------------------------------------------------------------------------
# N2: README documents what the token needs
# ---------------------------------------------------------------------------

def test_n2_readme_documents_token_permissions() -> None:
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "resolves a read-only GitHub token" not in readme
    assert "### Minimum token permissions" in readme
    for permission in ("Contents", "Metadata", "Pull requests", "Checks", "Commit statuses", "Members"):
        assert permission in readme


# ---------------------------------------------------------------------------
# N4: ai_assisted must be exactly 'unknown' or 'yes (<evidence>)'
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad", ["no", "human", "No", "Human", "yes", "Yes (x: y)", "yes ()", "yes (x: y", "", "maybe"])
def test_n4_ai_assisted_rejects_everything_but_unknown_or_yes_with_evidence(bad: str) -> None:
    with pytest.raises(ValueError, match="Invalid ai_assisted value"):
        PopulationRow(number=1, title="t", url="u", author="a", merged_by="b",
                      merged_at="2026-03-01T00:00:00Z", approvers="", final_check_status="NONE", ai_assisted=bad)
    with pytest.raises(ValueError, match="Invalid ai_assisted value"):
        ExceptionRow(rule_id="r", rule_title="t", controls="c", change_type="pull_request", number=1, commit_sha="s",
                     title="t", url="u", author="a", merged_by="b", merged_at="m", ticket="", emergency="no",
                     ai_assisted=bad, explain="e")


def test_n4_ai_assisted_accepts_valid_values() -> None:
    for good in ("unknown", "yes (copilot_trailer, high confidence: commit=abc trailer='x')"):
        PopulationRow(number=1, title="t", url="u", author="a", merged_by="b",
                      merged_at="2026-03-01T00:00:00Z", approvers="", final_check_status="NONE", ai_assisted=good)


# ---------------------------------------------------------------------------
# N5: quoted "false" in policy.yaml means false
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("raw", "expected"),
    [('"false"', False), ("'False'", False), ('"no"', False), ("false", False), ("no", False),
     ('"true"', True), ("true", True), ("yes", True), ('"Yes"', True)],
)
def test_n5_policy_booleans(tmp_path: Path, raw: str, expected: bool) -> None:
    path = tmp_path / "policy.yaml"
    path.write_text(f"require_approval_on_latest_commit: {raw}\n", encoding="utf-8")
    assert load_policy(path).require_approval_on_latest_commit is expected


def test_n5_policy_rejects_unclear_boolean(tmp_path: Path) -> None:
    path = tmp_path / "policy.yaml"
    path.write_text('require_approval_on_latest_commit: "sometimes"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="must be true or false"):
        load_policy(path)


# ---------------------------------------------------------------------------
# N6: CSV formula injection
# ---------------------------------------------------------------------------

def test_n6_csv_cells_that_start_a_formula_are_neutralised(tmp_path: Path) -> None:
    rows, exceptions, completeness, run_log = _collect(_landing_routes())
    evil_titles = ['=HYPERLINK("https://evil.example","x")', "+1+1", "-2+3", "@SUM(A1)", "\tcmd"]
    evil_rows = [
        PopulationRow(**{**rows[0].__dict__, "title": title, "number": 100 + i}) for i, title in enumerate(evil_titles)
    ]
    written = write_auditor_package(tmp_path, evil_rows, [], completeness, run_log=run_log)
    with written["population_csv"].open(encoding="utf-8", newline="") as fh:
        csv_titles = [r["title"] for r in csv.DictReader(fh)]
    assert csv_titles == ["'" + t for t in evil_titles]
    xlsx_titles = [row[4] for row in read_xlsx_sheets(written["xlsx"])["Population"][1:]]
    assert xlsx_titles == evil_titles  # the XLSX keeps the original text; inline strings are never evaluated


# ---------------------------------------------------------------------------
# N7: truncated git notes trees are walked, not silently cut short
# ---------------------------------------------------------------------------

def test_n7_truncated_notes_tree_is_walked() -> None:
    note_sha = "ab" + "cd" * 19
    routes = {
        "/repos/acme/notes/git/ref/notes/ai": {"object": {"sha": "notescommit"}},
        "/repos/acme/notes/git/commits/notescommit": {"tree": {"sha": "roottree"}},
        "/repos/acme/notes/git/trees/roottree": {
            "truncated": True,
            "tree": [{"path": "ab", "type": "tree", "sha": "subtree"}],
        },
        "/repos/acme/notes/git/trees/subtree": {
            "truncated": False,
            "tree": [{"path": note_sha[2:], "type": "blob", "sha": "noteblob"}],
        },
    }

    def transport(full_url: str, headers: dict[str, str]):
        parsed = urllib.parse.urlparse(full_url)
        payload = routes[parsed.path]
        if parsed.path.endswith("roottree") and "recursive=1" not in parsed.query:
            payload = {"truncated": False, "tree": payload["tree"]}
        return 200, {}, json.dumps(payload).encode("utf-8")

    notes = GitHubClient(token="t", transport=transport).get_git_notes_map("acme", "notes")
    assert notes == {note_sha: "noteblob"}


# ---------------------------------------------------------------------------
# N8: gh is never picked up from the working directory
# ---------------------------------------------------------------------------

def _plant_gh(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    name = "gh.cmd" if sys.platform == "win32" else "gh"
    planted = directory / name
    planted.write_text("@echo planted\n" if sys.platform == "win32" else "#!/bin/sh\necho planted\n", encoding="utf-8")
    planted.chmod(0o755)
    return planted


def test_n8_gh_in_working_directory_is_ignored(tmp_path: Path) -> None:
    work = tmp_path / "client-repo"
    _plant_gh(work)
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    for path_value in (str(empty), os.pathsep.join([".", str(empty)]), os.pathsep.join([str(work), str(empty)]),
                       os.pathsep.join(["", str(empty)])):
        assert find_gh_executable({"PATH": path_value, "PATHEXT": ".EXE;.CMD"}, cwd=work) is None, path_value


def test_n8_gh_on_path_is_found(tmp_path: Path) -> None:
    real_bin = tmp_path / "real-bin"
    planted = _plant_gh(real_bin)
    found = find_gh_executable({"PATH": str(real_bin), "PATHEXT": ".EXE;.CMD"}, cwd=tmp_path / "elsewhere")
    assert found is not None and Path(found) == planted
