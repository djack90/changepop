"""Strictly read-only GitHub REST API client with completeness logging."""

from __future__ import annotations

import email.utils
import http.client
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from changepop import APP_NAME, __version__
from changepop.models import ApiCallRecord

GITHUB_API_BASE = "https://api.github.com"
GITHUB_API_HOST = "api.github.com"

TransportFunc = Callable[[str, dict[str, str]], tuple[int, dict[str, str], bytes]]

_LINK_NEXT_RE = re.compile(r'<([^>]+)>\s*;\s*rel="next"')


class GitHubClientError(RuntimeError):
    """Raised when a GitHub API request fails."""

    def __init__(
        self, message: str, status_code: int | None = None, headers: dict[str, str] | None = None
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}


class RateLimitError(GitHubClientError):
    """Raised when collection stops because GitHub's API rate limit was reached."""


class ReadOnlyViolationError(RuntimeError):
    """Raised if any code path attempts a non-GET request."""


class NetworkPolicyViolationError(RuntimeError):
    """Raised if any code path targets a destination other than api.github.com."""


def is_allowed_api_url(url: str) -> bool:
    """Return True only for https URLs on api.github.com (no other host, port or scheme)."""
    parsed = urllib.parse.urlparse(url)
    return parsed.scheme == "https" and parsed.netloc.lower() == GITHUB_API_HOST


class _GitHubOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow redirects only to https://api.github.com; refuse every other destination.

    urllib's default handler follows redirects to any host and copies every request header,
    including Authorization, onto the new request. That would send the user's token to
    whatever host a redirect names, so redirects off api.github.com are refused outright.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        if not is_allowed_api_url(newurl):
            raise NetworkPolicyViolationError(
                f"Refused HTTP {code} redirect from {req.full_url} to {newurl}: "
                "changepop only talks to https://api.github.com and never forwards the token elsewhere."
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_GitHubOnlyRedirectHandler)


def _default_urllib_transport(
    full_url: str, headers: dict[str, str]
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(full_url, headers=headers, method="GET")
    try:
        with _OPENER.open(req, timeout=30) as resp:
            status = resp.status
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            body = resp.read()
            return status, resp_headers, body
    except urllib.error.HTTPError as exc:
        body = exc.read() if exc.fp is not None else b""
        msg = body.decode("utf-8", errors="replace")
        raise GitHubClientError(
            f"GitHub API HTTP {exc.code} for {full_url}: {msg}",
            status_code=exc.code,
            headers=dict(exc.headers.items()) if exc.headers is not None else None,
        ) from exc
    except urllib.error.URLError as exc:
        raise GitHubClientError(
            f"Network error contacting GitHub API ({full_url}): {exc}"
        ) from exc
    except (http.client.HTTPException, OSError) as exc:
        # Dropped connections (e.g. RemoteDisconnected) and socket timeouts are not URLErrors.
        raise GitHubClientError(
            f"Network error contacting GitHub API ({full_url}): {exc.__class__.__name__}: {exc}"
        ) from exc


@dataclass(frozen=True)
class RateLimitDetails:
    """What a rate-limited response said, following GitHub's documented headers.

    https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api
    """

    kind: str  # "primary" (hourly quota used up) or "secondary" (too many requests too fast)
    wait_seconds: float | None  # None: GitHub gave no time, so back off exponentially from 60 s
    resume_epoch: float | None
    limit: str
    used: str
    resource: str

    def describe(self) -> str:
        if self.kind == "primary":
            used = f"{self.used} of {self.limit}" if self.used and self.limit else "all"
            resource = f", resource '{self.resource}'" if self.resource else ""
            return f"GitHub API rate limit reached ({used} requests used this hour{resource})"
        return "GitHub secondary rate limit reached (too many requests in a short time)"


def _server_epoch(headers: dict[str, str], fallback: float) -> float:
    """GitHub's own clock from the Date header, so a skewed local clock cannot shorten the wait."""
    value = headers.get("date")
    if value:
        try:
            return email.utils.parsedate_to_datetime(value).timestamp()
        except (TypeError, ValueError, IndexError, OverflowError):
            pass
    return fallback


def rate_limit_details(exc: GitHubClientError, now_epoch: float) -> RateLimitDetails | None:
    """Return RateLimitDetails if the error is a primary or secondary rate limit, else None.

    GitHub signals a primary limit with 403/429 and x-ratelimit-remaining: 0 (wait until
    x-ratelimit-reset), and a secondary limit with 403/429 plus retry-after or a message
    (wait retry-after seconds, else at least one minute, increasing exponentially).
    """
    if exc.status_code not in (403, 429):
        return None
    headers = exc.headers
    remaining = (headers.get("x-ratelimit-remaining") or "").strip()
    retry_after = (headers.get("retry-after") or "").strip()
    text = str(exc).lower()
    if not (remaining == "0" or retry_after or "rate limit" in text or exc.status_code == 429):
        return None

    server_now = _server_epoch(headers, now_epoch)
    primary = remaining == "0" or ("secondary" not in text and "api rate limit exceeded" in text)
    wait: float | None = None
    resume: float | None = None
    reset = (headers.get("x-ratelimit-reset") or "").strip()
    if retry_after.isdigit():
        wait = max(float(retry_after), 1.0)
        resume = server_now + wait
    elif remaining == "0" and reset.isdigit():
        wait = max(float(reset) - server_now + 1.0, 1.0)
        resume = server_now + wait
    return RateLimitDetails(
        kind="primary" if primary else "secondary",
        wait_seconds=wait,
        resume_epoch=resume,
        limit=(headers.get("x-ratelimit-limit") or "").strip(),
        used=(headers.get("x-ratelimit-used") or "").strip(),
        resource=(headers.get("x-ratelimit-resource") or "").strip(),
    )


def _is_permission_403(exc: GitHubClientError) -> bool:
    """A 403 that is about access, not rate limiting."""
    return exc.status_code == 403 and rate_limit_details(exc, time.time()) is None


def format_duration(seconds: float) -> str:
    total = int(round(seconds))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours} h {minutes} min"
    if minutes:
        return f"{minutes} min {secs} s"
    return f"{secs} s"


def format_resume_time(epoch: float) -> str:
    utc = datetime.fromtimestamp(epoch, timezone.utc)
    local = datetime.fromtimestamp(epoch).astimezone()
    return f"{utc:%Y-%m-%d %H:%M:%S} UTC ({local:%H:%M:%S} your local time)"


def _print_to_stderr(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


RATE_LIMIT_MODES = ("wait", "stop")
_RETRYABLE_STATUS = {500, 502, 503, 504}


class GitHubClient:
    """Read-only client for https://api.github.com that records every call made.

    Every request is a GET, so a request that failed on a dropped connection or a GitHub
    5xx is retried (max_retries times, with exponential backoff). Each failed attempt is
    recorded in the API call log.

    When GitHub's rate limit is reached, rate_limit_mode decides what happens:
      - "wait": announce when the limit resets, sleep until then, and retry the same request
        (secondary limits without a retry-after wait 60 s, then twice as long each time, and
        give up with RateLimitError after max_rate_limit_waits waits on one request).
      - "stop": raise RateLimitError at once, saying when the limit resets.
    The client never returns partial results for a rate-limited request: it either retries
    the same request or raises.
    """

    max_retries: int = 3
    retry_backoff_seconds: float = 2.0
    rate_limit_mode: str = "wait"
    max_rate_limit_waits: int = 5
    secondary_backoff_seconds: float = 60.0
    max_rate_limit_wait_seconds: float = 3900.0  # a primary limit resets within an hour
    _sleep = staticmethod(time.sleep)
    _epoch = staticmethod(time.time)
    _notify = staticmethod(_print_to_stderr)

    def __init__(
        self,
        token: str | None = None,
        transport: TransportFunc | None = None,
        clock: Callable[[], str] | None = None,
        rate_limit_mode: str = "wait",
    ) -> None:
        if rate_limit_mode not in RATE_LIMIT_MODES:
            raise ValueError(f"rate_limit_mode must be one of {RATE_LIMIT_MODES}, not {rate_limit_mode!r}")
        self._token = token
        self._transport = transport or _default_urllib_transport
        self._clock = clock or (
            lambda: datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        )
        self.rate_limit_mode = rate_limit_mode
        self.api_calls: list[ApiCallRecord] = []

    def _handle_rate_limit(self, details: RateLimitDetails, waits_so_far: int, status_code: int) -> None:
        """Sleep until the limit resets (wait mode) or raise RateLimitError (stop mode / give up)."""
        wait = details.wait_seconds
        if wait is None:
            wait = self.secondary_backoff_seconds * (2 ** (waits_so_far - 1))
        resume_epoch = details.resume_epoch if details.wait_seconds is not None else self._epoch() + wait
        resume_text = format_resume_time(resume_epoch)
        calls = len(self.api_calls)

        if self.rate_limit_mode == "stop":
            raise RateLimitError(
                f"{details.describe()} after {calls} request(s) in this run. Collection stopped "
                f"because --on-rate-limit stop was given. GitHub allows requests again at "
                f"{resume_text}. Run the same command again after that, or leave out "
                f"--on-rate-limit stop to have changepop wait and resume by itself.",
                status_code=status_code,
            )
        if waits_so_far > self.max_rate_limit_waits:
            raise RateLimitError(
                f"{details.describe()}, and the same request was still limited after "
                f"{self.max_rate_limit_waits} waits. Collection stopped. Run the same command "
                f"again later.",
                status_code=status_code,
            )
        if wait > self.max_rate_limit_wait_seconds:
            raise RateLimitError(
                f"{details.describe()}. GitHub asks to wait {format_duration(wait)} (until "
                f"{resume_text}), longer than the {format_duration(self.max_rate_limit_wait_seconds)} "
                f"changepop will wait. Collection stopped. Run the same command again after that time.",
                status_code=status_code,
            )
        self._notify(
            f"{details.describe()}. Waiting {format_duration(wait)}, until {resume_text}, then "
            f"resuming automatically (wait {waits_so_far} of at most {self.max_rate_limit_waits} "
            f"for this request). Press Ctrl+C to stop instead; nothing is written until "
            f"collection finishes."
        )
        self._sleep(wait)
        self._notify("Resuming collection.")

    def now(self) -> str:
        """Current UTC time from the client's clock (injectable for tests)."""
        return self._clock()

    def _record(
        self, timestamp_utc: str, base_url: str, params: dict[str, str], status: int, items: int, purpose: str
    ) -> None:
        self.api_calls.append(
            ApiCallRecord(
                sequence=len(self.api_calls) + 1,
                timestamp_utc=timestamp_utc,
                method="GET",
                url=base_url,
                params=params,
                status_code=status,
                items_returned=items,
                purpose=purpose,
            )
        )

    def request(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        purpose: str = "",
        method: str = "GET",
        allow_404: bool = False,
        allow_409: bool = False,
        allow_403: bool = False,
    ) -> tuple[Any, dict[str, str]]:
        """Perform a read-only GET to api.github.com, log it, and return (json, headers).

        Returns (None, {}) when an allowed error status (404/409/permission 403) occurs.
        """
        if method.upper() != "GET":
            raise ReadOnlyViolationError(
                f"Write operations are strictly forbidden (attempted {method})."
            )

        if path.startswith("https://") or path.startswith("http://"):
            base_url = path
        else:
            norm_path = path if path.startswith("/") else f"/{path}"
            base_url = f"{GITHUB_API_BASE}{norm_path}"

        if not is_allowed_api_url(base_url):
            raise NetworkPolicyViolationError(
                f"Only https://api.github.com is allowed (attempted {base_url})."
            )

        str_params: dict[str, str] = {}
        if params:
            for k, v in params.items():
                if v is not None:
                    str_params[str(k)] = str(v)

        query_string = urllib.parse.urlencode(str_params)
        full_url = f"{base_url}?{query_string}" if query_string else base_url

        headers: dict[str, str] = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": f"{APP_NAME}/{__version__}",
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"

        timestamp_utc = self._clock()

        def _allowed(status: int | None, exc: GitHubClientError | None = None) -> bool:
            if allow_404 and status == 404:
                return True
            if allow_409 and status == 409:
                return True
            if allow_403 and status == 403:
                return exc is None or _is_permission_403(exc)
            return False

        attempt = 0
        rate_limit_waits = 0
        while True:
            try:
                status_code, resp_headers, body = self._transport(full_url, headers)
                break
            except GitHubClientError as exc:
                limited = rate_limit_details(exc, self._epoch())
                if limited is not None:
                    rate_limit_waits += 1
                    self._record(
                        timestamp_utc, base_url, str_params, int(exc.status_code or 0), 0,
                        f"{purpose} [{limited.kind} rate limit hit; on_rate_limit={self.rate_limit_mode}]",
                    )
                    self._handle_rate_limit(limited, rate_limit_waits, int(exc.status_code or 0))
                    timestamp_utc = self._clock()
                    continue
                if _allowed(exc.status_code, exc):
                    self._record(timestamp_utc, base_url, str_params, int(exc.status_code or 0), 0, purpose)
                    return None, {}
                retryable = exc.status_code is None or exc.status_code in _RETRYABLE_STATUS
                if not retryable or attempt >= self.max_retries:
                    raise
                attempt += 1
                reason = f"HTTP {exc.status_code}" if exc.status_code else "network error"
                self._record(
                    timestamp_utc, base_url, str_params, int(exc.status_code or 0), 0,
                    f"{purpose} [attempt {attempt} failed: {reason}; retrying]",
                )
                self._sleep(self.retry_backoff_seconds * (2 ** (attempt - 1)))
                timestamp_utc = self._clock()

        if _allowed(status_code):
            self._record(timestamp_utc, base_url, str_params, status_code, 0, purpose)
            return None, {}

        data = json.loads(body.decode("utf-8")) if body else None
        self._record(timestamp_utc, base_url, str_params, status_code, self._count_items(data), purpose)
        return data, {k.lower(): v for k, v in (resp_headers or {}).items()}

    def request_json(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        purpose: str = "",
        method: str = "GET",
        allow_404: bool = False,
        allow_409: bool = False,
        allow_403: bool = False,
    ) -> Any:
        """Perform a strictly read-only GET request to api.github.com, log it, and return JSON."""
        data, _headers = self.request(
            path,
            params=params,
            purpose=purpose,
            method=method,
            allow_404=allow_404,
            allow_409=allow_409,
            allow_403=allow_403,
        )
        return data

    @staticmethod
    def _count_items(data: Any) -> int:
        if isinstance(data, list):
            return len(data)
        if isinstance(data, dict):
            for key in ("check_runs", "statuses", "items", "commits", "tree"):
                if key in data and isinstance(data[key], list):
                    return len(data[key])
            return 1
        return 0

    def _paginate(self, path: str, purpose: str, per_page: int = 100, extra: dict[str, Any] | None = None) -> list[Any]:
        items: list[Any] = []
        page = 1
        while True:
            params = dict(extra or {})
            params.update({"per_page": per_page, "page": page})
            page_items = self.request_json(path, params=params, purpose=f"{purpose} (page {page})")
            if not page_items:
                break
            items.extend(page_items)
            if len(page_items) < per_page:
                break
            page += 1
        return items

    def get_repository(self, owner: str, repo: str) -> dict[str, Any]:
        """Fetch repository metadata (including default_branch)."""
        return self.request_json(
            f"/repos/{owner}/{repo}",
            purpose="Fetch repository metadata and default branch",
        )

    def list_org_repos(
        self, org: str, per_page: int = 100
    ) -> list[dict[str, Any]]:
        """Fetch all repositories in a GitHub organization across all pages, sorted by full_name."""
        all_repos = self._paginate(
            f"/orgs/{org}/repos",
            purpose=f"List repositories in organization '{org}'",
            per_page=per_page,
            extra={"type": "all", "sort": "full_name", "direction": "asc"},
        )
        all_repos.sort(
            key=lambda r: str(r.get("full_name") or r.get("name") or "").lower()
        )
        return all_repos

    def list_closed_pulls_page(
        self,
        owner: str,
        repo: str,
        base_branch: str,
        page: int,
        per_page: int = 100,
    ) -> list[dict[str, Any]]:
        """Fetch one page of closed pull requests targeting base_branch sorted by updated desc."""
        return self.request_json(
            f"/repos/{owner}/{repo}/pulls",
            params={
                "state": "closed",
                "base": base_branch,
                "sort": "updated",
                "direction": "desc",
                "per_page": per_page,
                "page": page,
            },
            purpose=f"List closed PRs targeting '{base_branch}' (page {page})",
        )

    def get_pull(self, owner: str, repo: str, number: int) -> dict[str, Any]:
        """Fetch detailed pull request object (includes merged_by)."""
        return self.request_json(
            f"/repos/{owner}/{repo}/pulls/{number}",
            purpose=f"Fetch PR #{number} detail (merged_by)",
        )

    def list_pull_reviews(
        self, owner: str, repo: str, number: int, per_page: int = 100
    ) -> list[dict[str, Any]]:
        """Fetch all reviews for a pull request across all pages."""
        return self._paginate(
            f"/repos/{owner}/{repo}/pulls/{number}/reviews",
            purpose=f"Fetch reviews for PR #{number}",
            per_page=per_page,
        )

    def list_commit_check_runs(
        self, owner: str, repo: str, ref: str, per_page: int = 100
    ) -> list[dict[str, Any]] | None:
        """Fetch every check run (including superseded re-runs) for a commit SHA.

        filter=all returns the full history so results can be judged as of the window end.
        Returns None when the token is not allowed to read check runs (a 403 that is not a rate
        limit, on any page): fine-grained personal access tokens cannot read check runs on private
        repositories. A partial list is never returned. Rate limits still wait or stop as usual.
        """
        all_runs: list[dict[str, Any]] = []
        page = 1
        while True:
            data, _headers = self.request(
                f"/repos/{owner}/{repo}/commits/{ref}/check-runs",
                params={"filter": "all", "per_page": per_page, "page": page},
                purpose=f"Fetch all check-runs for commit {ref[:12]} (page {page})",
                allow_403=True,
            )
            if data is None and self.api_calls and self.api_calls[-1].status_code == 403:
                return None
            resp: dict[str, Any] = data or {}
            runs = resp.get("check_runs", [])
            all_runs.extend(runs)
            if len(runs) < per_page or len(all_runs) >= resp.get("total_count", 0):
                break
            page += 1
        return all_runs

    def list_commit_statuses(
        self, owner: str, repo: str, ref: str, per_page: int = 100
    ) -> list[dict[str, Any]]:
        """Fetch the full history of commit statuses for a commit SHA (newest first)."""
        return self._paginate(
            f"/repos/{owner}/{repo}/commits/{ref}/statuses",
            purpose=f"Fetch commit status history for {ref[:12]}",
            per_page=per_page,
        )

    def list_pull_commits(
        self, owner: str, repo: str, number: int, per_page: int = 100
    ) -> list[dict[str, Any]]:
        """Fetch all commits belonging to a pull request (GitHub returns at most 250)."""
        return self._paginate(
            f"/repos/{owner}/{repo}/pulls/{number}/commits",
            purpose=f"Fetch commits for PR #{number}",
            per_page=per_page,
        )

    def list_branch_commits(
        self,
        owner: str,
        repo: str,
        branch: str,
        since_iso: str,
        until_iso: str | None = None,
        per_page: int = 100,
    ) -> list[dict[str, Any]]:
        """Fetch commits reachable from a branch with committer date >= since (and <= until)."""
        all_commits: list[dict[str, Any]] = []
        page = 1
        while True:
            params: dict[str, Any] = {"sha": branch, "since": since_iso, "per_page": per_page, "page": page}
            if until_iso:
                params["until"] = until_iso
            page_items: list[dict[str, Any]] | None = self.request_json(
                f"/repos/{owner}/{repo}/commits",
                params=params,
                purpose=f"List commits on branch '{branch}' since {since_iso} (page {page})",
                allow_409=True,
            )
            if not page_items:
                break
            all_commits.extend(page_items)
            if len(page_items) < per_page:
                break
            page += 1
        return all_commits

    def list_branch_activity(
        self,
        owner: str,
        repo: str,
        branch: str,
        stop_before_iso: str,
        per_page: int = 100,
    ) -> tuple[list[dict[str, Any]] | None, bool]:
        """Fetch repository activity for refs/heads/<branch>, newest first, back past stop_before_iso.

        Returns (events, reached_stop). events is None when the activity API is unavailable
        (404/409, or a 403 that is about access rather than rate limiting). reached_stop is True
        once an event older than stop_before_iso has been seen, which proves the log covers
        everything after that time.
        """
        events: list[dict[str, Any]] = []
        params: dict[str, Any] = {
            "ref": f"refs/heads/{branch}",
            "direction": "desc",
            "per_page": per_page,
        }
        page = 1
        while True:
            data, headers = self.request(
                f"/repos/{owner}/{repo}/activity",
                params=params,
                purpose=f"List repository activity on '{branch}' (page {page})",
                allow_404=True,
                allow_409=True,
                allow_403=True,
            )
            if data is None:
                return (events if page > 1 else None), False
            for event in data:
                events.append(event)
                if str(event.get("timestamp") or "") < stop_before_iso:
                    return events, True
            match = _LINK_NEXT_RE.search(headers.get("link", "") or "")
            if not data or not match:
                return events, False
            next_query = urllib.parse.parse_qs(urllib.parse.urlparse(match.group(1)).query)
            cursor = (next_query.get("after") or [""])[0]
            if not cursor:
                return events, False
            params = {**params, "after": cursor}
            page += 1

    def compare_commits(self, owner: str, repo: str, base: str, head: str) -> dict[str, Any]:
        """Compare two commits (commits are capped at 250 and files at 300 by GitHub)."""
        return self.request_json(
            f"/repos/{owner}/{repo}/compare/{base}...{head}",
            purpose=f"Compare {base[:12]}...{head[:12]} for a default-branch landing",
        ) or {}

    def list_commit_pulls(
        self, owner: str, repo: str, commit_sha: str, per_page: int = 100
    ) -> list[dict[str, Any]]:
        """Fetch pull requests associated with a commit SHA."""
        return self.request_json(
            f"/repos/{owner}/{repo}/commits/{commit_sha}/pulls",
            params={"per_page": per_page, "page": 1},
            purpose=f"Check associated PRs for commit {commit_sha[:12]}",
        ) or []

    def list_team_members(
        self, org: str, team_slug: str, per_page: int = 100
    ) -> list[dict[str, Any]]:
        """Fetch all members of a GitHub organization team across all pages."""
        return self._paginate(
            f"/orgs/{org}/teams/{team_slug}/members",
            purpose=f"List members of team '{org}/{team_slug}'",
            per_page=per_page,
        )

    def list_pull_files(
        self, owner: str, repo: str, number: int, per_page: int = 100
    ) -> list[dict[str, Any]]:
        """Fetch all changed file entries for a pull request (GitHub returns at most 3000)."""
        return self._paginate(
            f"/repos/{owner}/{repo}/pulls/{number}/files",
            purpose=f"Fetch changed files for PR #{number}",
            per_page=per_page,
        )

    def get_commit_detail(
        self, owner: str, repo: str, ref: str
    ) -> dict[str, Any]:
        """Fetch detailed commit object (including files list)."""
        return self.request_json(
            f"/repos/{owner}/{repo}/commits/{ref}",
            purpose=f"Fetch commit detail and changed files for {ref[:12]}",
        ) or {}

    def _walk_notes_tree(
        self, owner: str, repo: str, tree_sha: str, prefix: str, notes_ref: str
    ) -> dict[str, str]:
        """Walk a git notes tree one level at a time (used when the recursive listing is truncated)."""
        tree_data = self.request_json(
            f"/repos/{owner}/{repo}/git/trees/{tree_sha}",
            purpose=f"Walk git notes subtree '{prefix or '/'}' for '{notes_ref}'",
            allow_404=True,
        )
        notes: dict[str, str] = {}
        if not isinstance(tree_data, dict):
            return notes
        for entry in tree_data.get("tree") or []:
            path = str(entry.get("path") or "").strip()
            sha = str(entry.get("sha") or "").strip()
            if not path or not sha:
                continue
            if entry.get("type") == "tree":
                notes.update(self._walk_notes_tree(owner, repo, sha, prefix + path, notes_ref))
            elif entry.get("type") == "blob":
                notes[prefix + path] = sha
        return notes

    def get_git_notes_map(
        self, owner: str, repo: str, notes_ref: str = "refs/notes/ai"
    ) -> dict[str, str]:
        """Return mapping of {annotated_commit_sha: note_blob_sha} for a git notes ref."""
        subref = notes_ref[5:] if notes_ref.startswith("refs/") else notes_ref
        ref_data = self.request_json(
            f"/repos/{owner}/{repo}/git/ref/{subref}",
            purpose=f"Check git notes reference '{notes_ref}'",
            allow_404=True,
        )
        if not ref_data or not isinstance(ref_data, dict):
            return {}

        obj = ref_data.get("object") or {}
        notes_commit_sha = obj.get("sha") or ""
        if not notes_commit_sha:
            return {}

        commit_data = self.request_json(
            f"/repos/{owner}/{repo}/git/commits/{notes_commit_sha}",
            purpose=f"Fetch git notes commit {notes_commit_sha[:12]} for '{notes_ref}'",
            allow_404=True,
        )
        if not commit_data or not isinstance(commit_data, dict):
            return {}

        tree_sha = ((commit_data.get("tree") or {}).get("sha") or "").strip()
        if not tree_sha:
            return {}

        tree_data = self.request_json(
            f"/repos/{owner}/{repo}/git/trees/{tree_sha}",
            params={"recursive": "1"},
            purpose=f"Fetch git notes tree {tree_sha[:12]} for '{notes_ref}'",
            allow_404=True,
        )
        if not tree_data or not isinstance(tree_data, dict):
            return {}

        if tree_data.get("truncated"):
            # GitHub caps recursive tree listings; walk the fan-out directories instead so no
            # note is silently dropped.
            raw_map = self._walk_notes_tree(owner, repo, tree_sha, "", notes_ref)
        else:
            raw_map = {
                str(entry.get("path") or "").strip(): str(entry.get("sha") or "").strip()
                for entry in tree_data.get("tree") or []
                if entry.get("type") == "blob"
            }

        notes_map: dict[str, str] = {}
        for raw_path, blob_sha in raw_map.items():
            if not raw_path or not blob_sha:
                continue
            annotated_sha = raw_path.replace("/", "")
            notes_map[annotated_sha] = blob_sha
        return notes_map
