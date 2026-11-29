"""Regression tests: what changepop does when GitHub's API rate limit is reached.

Required behavior: either wait for the reset with a clear message saying when it will resume,
or stop with a clear error. Never write a population that looks complete when collection
stopped early.
"""

from __future__ import annotations

import email.utils
import hashlib
import http.server
import json
import socketserver
import threading
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import pytest

import changepop.cli as cli
from changepop.cli import main
from changepop.github_client import (
    GitHubClient,
    GitHubClientError,
    RateLimitError,
    _default_urllib_transport,
    rate_limit_details,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
EVIDENCE = ("population.csv", "exceptions.csv", "completeness.csv", "completeness.json",
            "methodology.csv", "changepop.xlsx", "manifest.json")

# GitHub's clock at the moment of the rate-limited response, and the reset it announces.
SERVER_NOW = 1794150000  # 2026-11-08T14:20:00Z
RESET = SERVER_NOW + 1800
RESUME_UTC = datetime.fromtimestamp(RESET + 1, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
# The local machine's clock is two hours slow: the wait must come from GitHub's Date header.
LOCAL_NOW = SERVER_NOW - 7200

# Body and headers in the shape GitHub returns them (captured from a real 403 on 2026-11-08,
# authenticated wording).
PRIMARY_BODY = (
    '{"message":"API rate limit exceeded for user ID 1234567. If you reach out to GitHub Support '
    'for help, please include the request ID 0000:0000:0000000:0000000:00000000.",'
    '"documentation_url":"https://docs.github.com/rest/overview/rate-limits-for-the-rest-api","status":"403"}'
)
PRIMARY_HEADERS = {
    "Date": email.utils.formatdate(SERVER_NOW, usegmt=True),
    "X-RateLimit-Limit": "5000",
    "X-RateLimit-Remaining": "0",
    "X-RateLimit-Used": "5000",
    "X-RateLimit-Resource": "core",
    "X-RateLimit-Reset": str(RESET),
}
SECONDARY_BODY = (
    '{"message":"You have exceeded a secondary rate limit. Please wait a few minutes before you try again.",'
    '"documentation_url":"https://docs.github.com/free-pro-team@latest/rest/overview/rate-limits-for-the-rest-api"}'
)


def primary_limit(url: str) -> GitHubClientError:
    return GitHubClientError(f"GitHub API HTTP 403 for {url}: {PRIMARY_BODY}", 403, dict(PRIMARY_HEADERS))


def secondary_limit(url: str) -> GitHubClientError:
    headers = {"Date": PRIMARY_HEADERS["Date"], "X-RateLimit-Remaining": "4321"}
    return GitHubClientError(f"GitHub API HTTP 403 for {url}: {SECONDARY_BODY}", 403, headers)


# ---------------------------------------------------------------------------
# A small repository: one reviewed PR and one direct push (two commits) in May 2026
# ---------------------------------------------------------------------------

def _commit(sha: str, date: str, message: str, parents: list[str], login: str) -> dict[str, Any]:
    return {
        "sha": sha, "html_url": f"https://github.com/acme/land/commit/{sha}",
        "author": {"login": login}, "committer": {"login": login},
        "parents": [{"sha": p} for p in parents],
        "commit": {"message": message, "author": {"name": login, "date": date},
                   "committer": {"name": login, "date": date}},
    }


def _event(ts: str, kind: str, before: str, after: str, actor: str) -> dict[str, Any]:
    return {"timestamp": ts, "activity_type": kind, "before": before, "after": after,
            "ref": "refs/heads/main", "actor": {"login": actor}}


def _routes() -> dict[str, Any]:
    h7 = _commit("h7", "2026-05-09T10:00:00Z", "Feature work", ["base0"], "bob")
    push1 = _commit("push1", "2026-05-14T10:00:00Z", "First pushed commit", ["m7"], "dave")
    push2 = _commit("push2", "2026-05-15T07:59:00Z", "Second pushed commit", ["push1"], "dave")
    pr = {
        "number": 7, "title": "Feature", "html_url": "https://github.com/acme/land/pull/7",
        "merged_at": "2026-05-10T10:00:00Z", "updated_at": "2026-05-10T10:00:00Z",
        "base": {"ref": "main"}, "head": {"sha": "h7", "ref": "feat"}, "merge_commit_sha": "m7",
        "user": {"login": "bob"}, "labels": [],
    }
    routes: dict[str, Any] = {
        "/repos/acme/land": {"default_branch": "main", "created_at": "2020-01-01T00:00:00Z"},
        "/repos/acme/land/pulls": [pr],
        "/repos/acme/land/pulls/7": {**pr, "merged_by": {"login": "alice"}, "body": ""},
        "/repos/acme/land/pulls/7/commits": [h7],
        "/repos/acme/land/pulls/7/files": [{"filename": "src/app.py"}],
        "/repos/acme/land/pulls/7/reviews": [
            {"id": 1, "user": {"login": "alice"}, "state": "APPROVED",
             "submitted_at": "2026-05-10T09:00:00Z", "commit_id": "h7"}
        ],
        "/repos/acme/land/activity": [
            _event("2026-05-15T08:00:00Z", "push", "m7", "push2", "dave"),
            _event("2026-05-10T10:00:01Z", "pr_merge", "base0", "m7", "alice"),
            _event("2026-04-01T00:00:00Z", "push", "0" * 40, "base0", "erin"),
        ],
        "/repos/acme/land/compare/m7...push2": {"commits": [push1, push2], "files": [{"filename": "hotfix.py"}]},
        "/repos/acme/land/commits/push2/pulls": [],
    }
    for sha in ("h7", "push2"):
        routes[f"/repos/acme/land/commits/{sha}/check-runs"] = {"total_count": 0, "check_runs": []}
        routes[f"/repos/acme/land/commits/{sha}/statuses"] = []
    return routes


class FixtureTransport:
    """Offline GitHub: serves _routes(); raises a rate-limit error on the chosen call numbers."""

    def __init__(self, fail_on: set[int] | Callable[[int], bool] = frozenset(),
                 error: Callable[[str], GitHubClientError] = primary_limit) -> None:
        self.routes = _routes()
        self.fail_on = fail_on
        self.error = error
        self.calls = 0

    def __call__(self, full_url: str, headers: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
        self.calls += 1
        failing = self.fail_on(self.calls) if callable(self.fail_on) else self.calls in self.fail_on
        if failing:
            raise self.error(full_url)
        path = urllib.parse.urlparse(full_url).path
        if "/git/ref/" in path:
            return 404, {}, b'{"message": "Not Found"}'
        if path not in self.routes:
            raise AssertionError(f"Unmapped route {path}")
        return 200, {}, json.dumps(self.routes[path]).encode("utf-8")


class Harness:
    """Runs the real CLI with an offline transport, a fake sleep and a skewed local clock."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, transport: FixtureTransport,
                 sleep: Callable[[float], None] | None = None) -> None:
        self.transport = transport
        self.sleeps: list[float] = []
        self._sleep = sleep
        monkeypatch.setenv("GITHUB_TOKEN", "test-token")
        monkeypatch.chdir(REPO_ROOT)
        monkeypatch.setattr(cli, "GitHubClient", self._make_client)

    def _make_client(self, token: str | None = None, rate_limit_mode: str = "wait") -> GitHubClient:
        client = GitHubClient(token=token, transport=self.transport,
                              clock=lambda: "2026-07-01T00:00:00Z", rate_limit_mode=rate_limit_mode)
        client._epoch = lambda: LOCAL_NOW
        client._sleep = self._sleep or self.sleeps.append
        return client

    def run(self, out_dir: Path, *extra: str) -> int:
        return main(["github", "--repo", "acme/land", "--from", "2026-05-01", "--to", "2026-05-31",
                     "-o", str(out_dir), *extra])


def _hashes(directory: Path) -> dict[str, str]:
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(directory.iterdir())}


@pytest.fixture(scope="module")
def clean_run_calls() -> int:
    """Number of API calls an uninterrupted run makes (every call is a place the limit can hit)."""
    transport = FixtureTransport()
    client = GitHubClient(token="t", transport=transport, clock=lambda: "2026-07-01T00:00:00Z")
    from changepop.collector import collect_population_and_exceptions

    rows, _exc, completeness, _log = collect_population_and_exceptions(
        client=client, repo_slug="acme/land", from_date="2026-05-01", to_date="2026-05-31")
    assert completeness.counts.merged_pr_count == 1 and completeness.counts.direct_push_count == 1
    assert len(rows) == 2
    return transport.calls


# ---------------------------------------------------------------------------
# What a rate-limited response is
# ---------------------------------------------------------------------------

def test_primary_limit_waits_until_reset_by_githubs_clock_not_the_local_one() -> None:
    details = rate_limit_details(primary_limit("https://api.github.com/x"), now_epoch=LOCAL_NOW)
    assert details is not None and details.kind == "primary"
    assert details.wait_seconds == 1801  # reset - GitHub's Date + 1 s, despite the 2 h local skew
    assert "5000 of 5000 requests used this hour, resource 'core'" in details.describe()


def test_secondary_limit_and_retry_after_are_recognised() -> None:
    details = rate_limit_details(secondary_limit("https://api.github.com/x"), now_epoch=SERVER_NOW)
    assert details is not None and details.kind == "secondary" and details.wait_seconds is None
    too_many = GitHubClientError("GitHub API HTTP 429 for u: {}", 429, {"Retry-After": "37"})
    details = rate_limit_details(too_many, now_epoch=SERVER_NOW)
    assert details is not None and details.wait_seconds == 37


def test_permission_403_is_not_a_rate_limit() -> None:
    forbidden = GitHubClientError(
        'GitHub API HTTP 403 for u: {"message":"Resource not accessible by personal access token"}',
        403, {"X-RateLimit-Remaining": "4999"})
    assert rate_limit_details(forbidden, now_epoch=SERVER_NOW) is None


def test_real_transport_keeps_githubs_rate_limit_headers() -> None:
    """The urllib transport must hand the 403's headers on, or the reset time is lost."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = PRIMARY_BODY.encode("utf-8")
            self.send_response(403, "rate limit exceeded")
            for name, value in PRIMARY_HEADERS.items():
                if name != "Date":
                    self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: Any) -> None:
            pass

    with socketserver.TCPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with pytest.raises(GitHubClientError) as caught:
                _default_urllib_transport(f"http://127.0.0.1:{server.server_address[1]}/repos/a/b", {})
        finally:
            server.shutdown()
    assert caught.value.status_code == 403
    assert caught.value.headers["x-ratelimit-remaining"] == "0"
    assert caught.value.headers["x-ratelimit-reset"] == str(RESET)
    assert rate_limit_details(caught.value, now_epoch=RESET - 60).kind == "primary"


# ---------------------------------------------------------------------------
# --on-rate-limit stop: a clear error, and nothing written, wherever the limit hits
# ---------------------------------------------------------------------------

def test_stop_mode_writes_nothing_wherever_the_limit_hits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clean_run_calls: int
) -> None:
    for call_number in range(1, clean_run_calls + 1):
        harness = Harness(monkeypatch, FixtureTransport(fail_on={call_number}))
        out = tmp_path / f"stopped_at_{call_number}"
        assert harness.run(out, "--on-rate-limit", "stop") == 1, call_number
        err = capsys.readouterr().err
        assert "GitHub API rate limit reached (5000 of 5000 requests used this hour, resource 'core')" in err
        assert f"GitHub allows requests again at {RESUME_UTC}" in err
        assert "Collection stopped because --on-rate-limit stop was given" in err
        assert "Collection did not finish, so no evidence files were written." in err
        assert not out.exists(), f"files written after the limit hit call {call_number}"
        assert harness.sleeps == []


def test_stopped_rerun_leaves_an_earlier_package_untouched_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "evidence"
    assert Harness(monkeypatch, FixtureTransport()).run(out) == 0
    before = _hashes(out)
    capsys.readouterr()

    assert Harness(monkeypatch, FixtureTransport(fail_on={5})).run(out, "--on-rate-limit", "stop") == 1
    err = capsys.readouterr().err
    assert f"The files already in {out} are from an earlier run and were left unchanged." in err
    assert _hashes(out) == before
    assert main(["verify", str(out)]) == 0


# ---------------------------------------------------------------------------
# --on-rate-limit wait (default): announce the resume time, wait, resume, same evidence
# ---------------------------------------------------------------------------

def test_wait_mode_resumes_and_produces_the_same_evidence_as_an_uninterrupted_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clean_run_calls: int
) -> None:
    reference = tmp_path / "uninterrupted"
    assert Harness(monkeypatch, FixtureTransport()).run(reference) == 0
    capsys.readouterr()

    for call_number in range(1, clean_run_calls + 1):
        harness = Harness(monkeypatch, FixtureTransport(fail_on={call_number}))
        out = tmp_path / f"waited_at_{call_number}"
        assert harness.run(out) == 0, call_number
        err = capsys.readouterr().err
        assert "GitHub API rate limit reached (5000 of 5000 requests used this hour, resource 'core')" in err
        assert f"Waiting 30 min 1 s, until {RESUME_UTC}" in err
        assert "then resuming automatically" in err and "Resuming collection." in err
        assert harness.sleeps == [1801.0]
        for name in EVIDENCE:
            assert (out / name).read_bytes() == (reference / name).read_bytes(), (call_number, name)
        log = json.loads((out / "run_log.json").read_text(encoding="utf-8"))
        assert any("primary rate limit hit; on_rate_limit=wait" in c["purpose"] for c in log["api_calls"])
        assert main(["verify", str(out)]) == 0


def test_retry_after_is_honoured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                 capsys: pytest.CaptureFixture[str]) -> None:
    def too_many(url: str) -> GitHubClientError:
        return GitHubClientError(f"GitHub API HTTP 429 for {url}: {SECONDARY_BODY}", 429,
                                 {"Date": PRIMARY_HEADERS["Date"], "Retry-After": "37"})

    harness = Harness(monkeypatch, FixtureTransport(fail_on={3}, error=too_many))
    assert harness.run(tmp_path / "out") == 0
    assert harness.sleeps == [37.0]
    assert "GitHub secondary rate limit reached" in capsys.readouterr().err


def test_secondary_limit_backs_off_exponentially_then_stops_without_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    harness = Harness(monkeypatch, FixtureTransport(fail_on=lambda n: n >= 4, error=secondary_limit))
    out = tmp_path / "out"
    assert harness.run(out) == 1
    assert harness.sleeps == [60.0, 120.0, 240.0, 480.0, 960.0]
    err = capsys.readouterr().err
    assert "still limited after 5 waits" in err
    assert "Collection did not finish, so no evidence files were written." in err
    assert not out.exists()


def test_ctrl_c_during_the_wait_writes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                               capsys: pytest.CaptureFixture[str]) -> None:
    def interrupted(seconds: float) -> None:
        raise KeyboardInterrupt

    harness = Harness(monkeypatch, FixtureTransport(fail_on={6}), sleep=interrupted)
    out = tmp_path / "out"
    assert harness.run(out) == 130
    err = capsys.readouterr().err
    assert "Press Ctrl+C to stop instead" in err
    assert "Stopped by Ctrl+C. Collection did not finish, so no evidence files were written." in err
    assert not out.exists()


def test_client_never_returns_partial_data_for_a_limited_request() -> None:
    """Stop mode raises RateLimitError; it never hands back an empty page as if the listing ended."""
    client = GitHubClient(token="t", transport=FixtureTransport(fail_on={2}), rate_limit_mode="stop")
    client._epoch = lambda: LOCAL_NOW
    client.get_repository("acme", "land")
    with pytest.raises(RateLimitError):
        client.list_closed_pulls_page("acme", "land", "main", page=1)
    with pytest.raises(ValueError):
        GitHubClient(rate_limit_mode="ignore")
