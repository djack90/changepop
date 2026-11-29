"""Offline test suite for Milestone 2: rules engine, policy.yaml, exceptions, and direct pushes."""

from __future__ import annotations

import csv
import json
import urllib.parse
from pathlib import Path
from typing import Any

import pytest

from changepop.collector import collect_population_and_exceptions
from changepop.exporter import write_exceptions_csv, write_population_csv
from changepop.github_client import GitHubClient
from changepop.models import EXCEPTIONS_CSV_COLUMNS, POPULATION_CSV_COLUMNS
from changepop.policy import PolicyConfig, load_policy
from changepop.rules import load_rules, parse_rule_yaml

M2_RULES_FIXTURES_DIR = Path(__file__).parent / "fixtures" / "m2" / "rules"


def _build_bundle_transport(bundle_path: Path):
    """Build an offline transport from a recorded route bundle JSON file."""
    bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    routes: dict[str, Any] = bundle["routes"]

    def transport(
        full_url: str, headers: dict[str, str]
    ) -> tuple[int, dict[str, str], bytes]:
        assert headers.get("Accept") == "application/vnd.github+json"
        parsed = urllib.parse.urlparse(full_url)
        if parsed.path not in routes:
            if "/git/ref/" in parsed.path:
                return 404, {"content-type": "application/json"}, b'{"message": "Not Found"}'
            if parsed.path.endswith("/files"):
                return 200, {"content-type": "application/json"}, b"[]"
            if parsed.path.startswith("/repos/acme/app/commits/"):
                return 200, {"content-type": "application/json"}, b'{"files": []}'
            raise AssertionError(
                f"Unmapped route {parsed.path!r} in fixture {bundle_path}"
            )
        payload = json.dumps(routes[parsed.path]).encode("utf-8")
        return 200, {"content-type": "application/json"}, payload

    return bundle, transport


def test_every_rule_has_positive_and_negative_fixtures() -> None:
    """Ensure every rule in rules/*.yaml ships with positive and negative fixtures."""
    rules = load_rules()
    rule_ids = {r.id for r in rules}
    assert {"no_approval", "self_approved", "approved_after_merge", "direct_push"}.issubset(
        rule_ids
    )

    for rule in rules:
        pos_file = M2_RULES_FIXTURES_DIR / rule.id / "positive.json"
        neg_file = M2_RULES_FIXTURES_DIR / rule.id / "negative.json"
        assert pos_file.is_file(), f"Missing positive fixture for rule {rule.id}: {pos_file}"
        assert neg_file.is_file(), f"Missing negative fixture for rule {rule.id}: {neg_file}"


@pytest.mark.parametrize(
    "rule_id",
    [
        "no_approval",
        "self_approved",
        "approved_after_merge",
        "direct_push",
        "no_review_ai_assisted",
    ],
)
def test_m2_rule_positive_and_negative_fixtures(rule_id: str, tmp_path: Path) -> None:
    """Verify positive fixture triggers rule_id and negative fixture does not."""
    rules = load_rules()

    # Positive case
    pos_bundle, pos_transport = _build_bundle_transport(
        M2_RULES_FIXTURES_DIR / rule_id / "positive.json"
    )
    pos_client = GitHubClient(
        token="test-tok",
        transport=pos_transport,
        clock=lambda: "2026-04-01T00:00:00Z",
    )
    pos_rows, pos_exceptions, pos_comp, _pos_log = collect_population_and_exceptions(
        client=pos_client,
        repo_slug=pos_bundle["repo"],
        from_date=pos_bundle["window"]["from"],
        to_date=pos_bundle["window"]["to"],
        rules=rules,
        reconcile_direct_pushes=True,
    )

    assert len(pos_rows) == 1
    triggered_in_pos = [exc for exc in pos_exceptions if exc.rule_id == rule_id]
    assert len(triggered_in_pos) == 1, f"Expected rule {rule_id} to trigger on positive fixture"
    assert rule_id in pos_rows[0].exceptions.split("; ")
    assert triggered_in_pos[0].explain != ""
    assert "{" not in triggered_in_pos[0].explain  # All template placeholders rendered
    assert pos_comp.counts.exception_count == len(pos_exceptions)

    # Export CSVs and check schema
    pop_csv = write_population_csv(pos_rows, tmp_path / f"{rule_id}_pop.csv")
    exc_csv = write_exceptions_csv(pos_exceptions, tmp_path / f"{rule_id}_exc.csv")
    with pop_csv.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        assert tuple(reader.fieldnames or ()) == POPULATION_CSV_COLUMNS
    with exc_csv.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        assert tuple(reader.fieldnames or ()) == EXCEPTIONS_CSV_COLUMNS

    # Negative case
    neg_bundle, neg_transport = _build_bundle_transport(
        M2_RULES_FIXTURES_DIR / rule_id / "negative.json"
    )
    neg_client = GitHubClient(
        token="test-tok",
        transport=neg_transport,
        clock=lambda: "2026-04-01T00:00:00Z",
    )
    neg_rows, neg_exceptions, _neg_comp, _neg_log = collect_population_and_exceptions(
        client=neg_client,
        repo_slug=neg_bundle["repo"],
        from_date=neg_bundle["window"]["from"],
        to_date=neg_bundle["window"]["to"],
        rules=rules,
        reconcile_direct_pushes=True,
    )

    assert len(neg_rows) == 1
    triggered_in_neg = [exc for exc in neg_exceptions if exc.rule_id == rule_id]
    assert len(triggered_in_neg) == 0, f"Expected rule {rule_id} NOT to trigger on negative fixture"
    assert neg_rows[0].exceptions == ""


def test_policy_allowed_approvers_users_and_teams(tmp_path: Path) -> None:
    """When policy.yaml lists approvers, only approvals from those users/teams count."""
    policy_file = tmp_path / "policy.yaml"
    policy_file.write_text(
        """
default_branch: "main"
allowed_approvers:
  users:
    - "sec-lead"
  teams:
    - "acme/release-approvers"
emergency_label: "hotfix-urgent"
ticket_pattern: "(SEC-\\\\d+)"
""",
        encoding="utf-8",
    )
    policy = load_policy(policy_file)
    assert policy.default_branch == "main"
    assert policy.emergency_label == "hotfix-urgent"

    # Use no_approval/negative.json where 'bob' approved PR #202.
    # Case A: team 'acme/release-approvers' contains only 'carol' -> 'bob' is NOT eligible -> triggers no_approval!
    bundle, base_transport = _build_bundle_transport(
        M2_RULES_FIXTURES_DIR / "no_approval" / "negative.json"
    )

    def transport_bob_ineligible(
        full_url: str, headers: dict[str, str]
    ) -> tuple[int, dict[str, str], bytes]:
        parsed = urllib.parse.urlparse(full_url)
        if parsed.path == "/orgs/acme/teams/release-approvers/members":
            return 200, {}, json.dumps([{"login": "carol"}]).encode("utf-8")
        return base_transport(full_url, headers)

    client_ineligible = GitHubClient(token="tok", transport=transport_bob_ineligible)
    rows_a, exc_a, _, _ = collect_population_and_exceptions(
        client=client_ineligible,
        repo_slug="acme/app",
        from_date="2026-03-01",
        to_date="2026-03-10",
        policy=policy,
    )
    assert len(rows_a) == 1
    assert rows_a[0].valid_approval_count == 0
    assert any(e.rule_id == "no_approval" for e in exc_a)

    # Case B: team 'acme/release-approvers' contains 'bob' -> 'bob' IS eligible -> 0 exceptions!
    def transport_bob_eligible(
        full_url: str, headers: dict[str, str]
    ) -> tuple[int, dict[str, str], bytes]:
        parsed = urllib.parse.urlparse(full_url)
        if parsed.path == "/orgs/acme/teams/release-approvers/members":
            return 200, {}, json.dumps([{"login": "bob"}]).encode("utf-8")
        return base_transport(full_url, headers)

    client_eligible = GitHubClient(token="tok", transport=transport_bob_eligible)
    rows_b, exc_b, _, _ = collect_population_and_exceptions(
        client=client_eligible,
        repo_slug="acme/app",
        from_date="2026-03-01",
        to_date="2026-03-10",
        policy=policy,
    )
    assert len(rows_b) == 1
    assert rows_b[0].valid_approval_count == 1
    assert len(exc_b) == 0


def test_emergency_label_and_ticket_extraction() -> None:
    """Emergency-labeled changes stay in the population and are marked emergency='yes'."""
    bundle, transport = _build_bundle_transport(
        M2_RULES_FIXTURES_DIR / "self_approved" / "positive.json"
    )
    client = GitHubClient(token="tok", transport=transport)
    rows, exceptions, _, _ = collect_population_and_exceptions(
        client=client,
        repo_slug=bundle["repo"],
        from_date=bundle["window"]["from"],
        to_date=bundle["window"]["to"],
        policy=PolicyConfig(),
    )
    assert len(rows) == 1
    assert rows[0].emergency == "yes"
    assert rows[0].ticket == "PROJ-301"
    assert len(exceptions) >= 1
    assert all(e.emergency == "yes" and e.ticket == "PROJ-301" for e in exceptions)


def test_rule_schema_validation_rejects_invalid_rules() -> None:
    """Verify parse_rule_yaml rejects unknown fields, operators, or template variables."""
    with pytest.raises(ValueError, match="unknown field"):
        parse_rule_yaml(
            {
                "id": "bad_field",
                "title": "Bad field",
                "controls": ["SOC2:CC8.1"],
                "when": {"non_existent_column": 1},
                "explain": "Failed",
            }
        )

    with pytest.raises(ValueError, match="unsupported operator"):
        parse_rule_yaml(
            {
                "id": "bad_op",
                "title": "Bad operator",
                "controls": ["SOC2:CC8.1"],
                "when": {"valid_approval_count": {"eval_code": "1 == 1"}},
                "explain": "Failed",
            }
        )

    with pytest.raises(ValueError, match="explain template references unknown field"):
        parse_rule_yaml(
            {
                "id": "bad_tpl",
                "title": "Bad template",
                "controls": ["SOC2:CC8.1"],
                "when": {"valid_approval_count": 0},
                "explain": "PR {secret_internal_var} failed",
            }
        )
