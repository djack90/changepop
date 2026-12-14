"""The committed sample package must verify, and must show what the README says it shows."""

from __future__ import annotations

import csv
from pathlib import Path

from changepop.detectors import load_detectors
from changepop.exporter import verify_manifest_file

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "cli-cli-2026-08-17-to-2026-08-23"


def test_committed_example_passes_changepop_verify() -> None:
    ok, messages = verify_manifest_file(EXAMPLE)
    assert ok, messages
    assert any("run-log file(s)" in m for m in messages), messages  # run_manifest.json checked too


def test_committed_example_has_an_exception_and_ai_rows_with_confidence() -> None:
    with (EXAMPLE / "population.csv").open(encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    with (EXAMPLE / "exceptions.csv").open(encoding="utf-8", newline="") as fh:
        exceptions = list(csv.DictReader(fh))
    assert exceptions, "the sample must show at least one exception"

    confidence = {d.id: d.confidence for d in load_detectors()}
    yes_rows = [r["ai_assisted"] for r in rows if r["ai_assisted"] != "unknown"]
    assert yes_rows, "the sample must show at least one AI-assisted 'yes' row"
    for value in yes_rows:
        assert value.startswith("yes (") and value.endswith(")")
        for entry in value[len("yes ("):-1].split("; "):
            detector_id, rest = entry.split(", ", 1)
            assert rest.startswith(f"{confidence[detector_id]} confidence: "), entry
