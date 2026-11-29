"""Organization policy loader and evaluator (policy.yaml)."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

if TYPE_CHECKING:
    from changepop.github_client import GitHubClient

DEFAULT_TICKET_PATTERN = r"([A-Z][A-Z0-9]+-\d+|#\d+)"
DEFAULT_EMERGENCY_LABEL = "emergency"

ALLOWED_POLICY_KEYS = {
    "default_branch",
    "allowed_approvers",
    "emergency_label",
    "ticket_pattern",
    "require_approval_on_latest_commit",
}


@dataclass(frozen=True)
class PolicyConfig:
    """Plain-English organization policy configuration."""

    default_branch: str = ""
    allowed_users: tuple[str, ...] = field(default_factory=tuple)
    allowed_teams: tuple[str, ...] = field(default_factory=tuple)
    emergency_label: str = DEFAULT_EMERGENCY_LABEL
    ticket_pattern: str = DEFAULT_TICKET_PATTERN
    require_approval_on_latest_commit: bool = False
    source_path: str = ""
    source_sha256: str = ""

    def has_approver_restriction(self) -> bool:
        """Return True if policy.yaml restricts which users or teams count as approvers."""
        return bool(self.allowed_users or self.allowed_teams)

    def resolve_eligible_approvers(
        self, client: GitHubClient, default_org: str
    ) -> set[str] | None:
        """Return lowercase set of eligible approver logins, or None if unrestricted."""
        if not self.has_approver_restriction():
            return None

        eligible: set[str] = {u.strip().lower() for u in self.allowed_users if u.strip()}
        for team_entry in self.allowed_teams:
            cleaned = team_entry.strip().lstrip("@")
            if not cleaned:
                continue
            if "/" in cleaned:
                org_name, team_slug = cleaned.split("/", 1)
            else:
                org_name, team_slug = default_org, cleaned
            members = client.list_team_members(org_name.strip(), team_slug.strip())
            for member in members:
                login = (member.get("login") or "").strip().lower()
                if login:
                    eligible.add(login)
        return eligible

    def extract_ticket(self, *texts: str | None) -> str:
        """Extract the first matching ticket reference from the provided text strings."""
        pattern = (self.ticket_pattern or "").strip()
        if not pattern:
            return ""
        compiled = re.compile(pattern)
        for text in texts:
            if not text:
                continue
            match = compiled.search(text)
            if match:
                return match.group(0)
        return ""

    def is_emergency_labeled(self, labels: list[dict[str, Any] | str] | None) -> bool:
        """Return True if any PR label matches emergency_label (case-insensitive)."""
        target = (self.emergency_label or "").strip().lower()
        if not target or not labels:
            return False
        for item in labels:
            if isinstance(item, dict):
                name = (item.get("name") or "").strip().lower()
            else:
                name = str(item).strip().lower()
            if name == target:
                return True
        return False


_TRUE_WORDS = {"true", "yes", "on", "1"}
_FALSE_WORDS = {"false", "no", "off", "0", ""}


def parse_yes_no(value: Any, field_name: str, source: Path) -> bool:
    """Read a true/false setting the way a non-programmer would write it.

    YAML already turns unquoted true/false/yes/no into booleans. Quoted text such as "false"
    would otherwise be a non-empty string, which Python treats as True, so words are mapped
    explicitly and anything unrecognised is rejected instead of guessed.
    """
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    text = str(value).strip().lower()
    if text in _TRUE_WORDS:
        return True
    if text in _FALSE_WORDS:
        return False
    raise ValueError(
        f"{field_name} in {source} must be true or false (got {value!r})."
    )


def load_policy(path: Path | None = None) -> PolicyConfig:
    """Load policy.yaml from disk, or return default PolicyConfig if path is None."""
    if path is None:
        default_path = Path("policy.yaml")
        if not default_path.is_file():
            return PolicyConfig()
        path = default_path

    raw_bytes = path.read_bytes()
    source_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    data = yaml.safe_load(raw_bytes.decode("utf-8"))
    if data is None:
        return PolicyConfig(source_path=str(path), source_sha256=source_sha256)
    if not isinstance(data, dict):
        raise ValueError(f"Policy file {path} must contain a YAML mapping.")

    unknown_keys = set(data.keys()) - ALLOWED_POLICY_KEYS
    if unknown_keys:
        raise ValueError(
            f"Unknown field(s) in {path}: {', '.join(sorted(unknown_keys))}. "
            f"Allowed fields: {', '.join(sorted(ALLOWED_POLICY_KEYS))}"
        )

    default_branch = str(data.get("default_branch") or "").strip()
    emergency_label = str(
        data.get("emergency_label")
        if data.get("emergency_label") is not None
        else DEFAULT_EMERGENCY_LABEL
    ).strip()
    ticket_pattern = str(
        data.get("ticket_pattern")
        if data.get("ticket_pattern") is not None
        else DEFAULT_TICKET_PATTERN
    ).strip()

    if ticket_pattern:
        try:
            re.compile(ticket_pattern)
        except re.error as exc:
            raise ValueError(
                f"Invalid regular expression in ticket_pattern ({ticket_pattern!r}): {exc}"
            ) from exc

    require_latest = parse_yes_no(
        data.get("require_approval_on_latest_commit", False),
        "require_approval_on_latest_commit",
        path,
    )

    users: list[str] = []
    teams: list[str] = []
    raw_approvers = data.get("allowed_approvers")
    if isinstance(raw_approvers, dict):
        raw_users = raw_approvers.get("users") or []
        raw_teams = raw_approvers.get("teams") or []
        if not isinstance(raw_users, list) or not isinstance(raw_teams, list):
            raise ValueError(
                "allowed_approvers.users and allowed_approvers.teams must be lists."
            )
        users.extend(str(u).strip() for u in raw_users if str(u).strip())
        teams.extend(str(t).strip() for t in raw_teams if str(t).strip())
    elif isinstance(raw_approvers, list):
        for entry in raw_approvers:
            text = str(entry).strip()
            if not text:
                continue
            if "/" in text or text.startswith("@"):
                teams.append(text)
            else:
                users.append(text)
    elif raw_approvers is not None:
        raise ValueError(
            "allowed_approvers in policy.yaml must be a mapping ({users, teams}) or a list."
        )

    return PolicyConfig(
        default_branch=default_branch,
        allowed_users=tuple(users),
        allowed_teams=tuple(teams),
        emergency_label=emergency_label,
        ticket_pattern=ticket_pattern,
        require_approval_on_latest_commit=require_latest,
        source_path=str(path),
        source_sha256=source_sha256,
    )
