"""Offline test suite for Milestone 3: AI detectors, ai_assisted column, and no_review_ai_assisted rule."""

from __future__ import annotations

import csv
import json
import urllib.parse
from pathlib import Path
from typing import Any

import pytest

from changepop.collector import collect_population_and_exceptions
from changepop.detectors import load_detectors, parse_detector_yaml
from changepop.exporter import write_exceptions_csv, write_population_csv
from changepop.github_client import GitHubClient
from changepop.models import PopulationRow

M3_DETECTORS_FIXTURES_DIR = Path(__file__).parent / "fixtures" / "m3" / "detectors"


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
                return (
                    404,
                    {"content-type": "application/json"},
                    b'{"message": "Not Found"}',
                )
            if parsed.path.endswith("/files"):
                return 200, {"content-type": "application/json"}, b"[]"
            raise AssertionError(
                f"Unmapped route {parsed.path!r} in fixture {bundle_path}"
            )
        payload = json.dumps(routes[parsed.path]).encode("utf-8")
        return 200, {"content-type": "application/json"}, payload

    return bundle, transport


def test_every_detector_has_positive_and_negative_fixtures_and_source() -> None:
    """Verify every detector in detectors/ai/*.yaml has positive/negative fixtures and a documented source."""
    detectors = load_detectors()
    expected_ids = {
        "claude_code_trailer",
        "copilot_trailer",
        "aider_trailer",
        "copilot_bot_author",
        "devin_bot_author",
        "copilot_branch_prefix",
        "git_ai_notes",
        "agent_trace_record",
    }
    assert expected_ids.issubset({d.id for d in detectors})

    for det in detectors:
        assert det.source, f"Detector {det.id} must have a non-empty source reference"
        pos_file = M3_DETECTORS_FIXTURES_DIR / det.id / "positive.json"
        neg_file = M3_DETECTORS_FIXTURES_DIR / det.id / "negative.json"
        assert pos_file.is_file(), f"Missing positive fixture for detector {det.id}: {pos_file}"
        assert neg_file.is_file(), f"Missing negative fixture for detector {det.id}: {neg_file}"


@pytest.mark.parametrize(
    "detector_id",
    [
        "claude_code_trailer",
        "copilot_trailer",
        "aider_trailer",
        "copilot_bot_author",
        "devin_bot_author",
        "copilot_branch_prefix",
        "git_ai_notes",
        "agent_trace_record",
    ],
)
def test_m3_detector_positive_and_negative_fixtures(
    detector_id: str, tmp_path: Path
) -> None:
    """Verify positive fixture marks row 'yes (<detector_id>, <confidence> confidence: ...)' and negative 'unknown'."""
    all_detectors = load_detectors()
    target_detector = [d for d in all_detectors if d.id == detector_id]
    assert len(target_detector) == 1

    # Positive fixture
    pos_bundle, pos_transport = _build_bundle_transport(
        M3_DETECTORS_FIXTURES_DIR / detector_id / "positive.json"
    )
    pos_client = GitHubClient(token="tok", transport=pos_transport)
    pos_rows, _pos_exc, pos_comp, _pos_log = collect_population_and_exceptions(
        client=pos_client,
        repo_slug=pos_bundle["repo"],
        from_date=pos_bundle["window"]["from"],
        to_date=pos_bundle["window"]["to"],
        detectors=target_detector,
        reconcile_direct_pushes=True,
        evaluate_ai=True,
    )

    assert len(pos_rows) == 1
    # Each "yes" names the detector, its confidence from the YAML, and the matched evidence.
    entry_prefix = f"yes ({detector_id}, {target_detector[0].confidence} confidence: "
    assert pos_rows[0].ai_assisted.startswith(entry_prefix), pos_rows[0].ai_assisted
    assert len(pos_rows[0].ai_assisted) > len(entry_prefix) + 1  # evidence is not empty
    assert pos_comp.counts.ai_assisted_count == 1

    # Negative fixture
    neg_bundle, neg_transport = _build_bundle_transport(
        M3_DETECTORS_FIXTURES_DIR / detector_id / "negative.json"
    )
    neg_client = GitHubClient(token="tok", transport=neg_transport)
    neg_rows, _neg_exc, neg_comp, _neg_log = collect_population_and_exceptions(
        client=neg_client,
        repo_slug=neg_bundle["repo"],
        from_date=neg_bundle["window"]["from"],
        to_date=neg_bundle["window"]["to"],
        detectors=target_detector,
        reconcile_direct_pushes=True,
        evaluate_ai=True,
    )

    assert len(neg_rows) == 1
    assert neg_rows[0].ai_assisted == "unknown"
    assert neg_comp.counts.ai_assisted_count == 0

    # Verify exported CSV never contains forbidden values in ai_assisted column
    pop_csv = write_population_csv(pos_rows + neg_rows, tmp_path / "pop.csv")
    with pop_csv.open("r", encoding="utf-8", newline="") as fh:
        for row_dict in csv.DictReader(fh):
            val = row_dict["ai_assisted"].strip()
            assert val == "unknown" or val.startswith("yes (")


def test_population_row_rejects_invalid_ai_assisted_values() -> None:
    """Verify PopulationRow enforces 'yes (...)' or 'unknown' only."""
    for invalid_val in ("", "maybe", "false", "true", "0", "1"):
        with pytest.raises(ValueError, match="Invalid ai_assisted value"):
            PopulationRow(
                number=1,
                title="Test",
                url="https://github.com/acme/app/pull/1",
                author="alice",
                merged_by="bob",
                merged_at="2026-03-01T00:00:00Z",
                approvers="",
                final_check_status="SUCCESS",
                ai_assisted=invalid_val,
            )


def test_detector_schema_validation_rejects_invalid_yaml() -> None:
    """Verify parse_detector_yaml rejects missing source, invalid confidence, or unknown pattern types."""
    with pytest.raises(ValueError, match="missing required field"):
        parse_detector_yaml(
            {
                "id": "missing_source",
                "pattern": {"type": "branch_prefix", "prefixes": ["ai/"]},
                "confidence": "high",
            }
        )

    with pytest.raises(ValueError, match="invalid confidence"):
        parse_detector_yaml(
            {
                "id": "bad_conf",
                "pattern": {"type": "branch_prefix", "prefixes": ["ai/"]},
                "confidence": "certain",
                "source": "https://example.com",
            }
        )

    with pytest.raises(ValueError, match="unsupported pattern.type"):
        parse_detector_yaml(
            {
                "id": "bad_type",
                "pattern": {"type": "llm_guess", "prompt": "did AI write this?"},
                "confidence": "high",
                "source": "https://example.com",
            }
        )


def test_m3_each_yes_entry_carries_its_detectors_confidence() -> None:
    """A change matched by several detectors lists every one with its own id, confidence and evidence."""
    from changepop.detectors import ChangeSignalContext, evaluate_ai_detectors

    detectors = {d.id: d for d in load_detectors()}
    chosen = [detectors["copilot_bot_author"], detectors["agent_trace_record"]]
    assert {d.confidence for d in chosen} == {"high", "medium"}  # two different levels on purpose

    ctx = ChangeSignalContext(author="Copilot", changed_files=[".agent-trace/traces.jsonl"])
    flag, evidence, column = evaluate_ai_detectors(chosen, ctx)

    assert flag == "yes"
    assert column == f"yes ({evidence})"
    entries = evidence.split("; ")
    assert len(entries) == 2
    for det, entry in zip(chosen, entries):
        assert entry.startswith(f"{det.id}, {det.confidence} confidence: "), entry
        assert entry.split(" confidence: ", 1)[1].strip()  # the matched evidence itself is shown
    PopulationRow(number=1, title="t", url="u", author="Copilot", merged_by="m", merged_at="2026-01-01T00:00:00Z",
                  approvers="", final_check_status="SUCCESS", ticket="", emergency="no", ai_assisted=column)
