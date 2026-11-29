"""Offline test suite for Milestone 4: Auditor package (XLSX, CSVs, Sample, Methodology, Completeness limits, manifest.json, and hash verification)."""

from __future__ import annotations

import csv
import json
import urllib.parse
from pathlib import Path

import pytest

from changepop import __version__
from changepop.cli import main
from changepop.collector import collect_population_and_exceptions
from changepop.exporter import (
    read_xlsx_sheets,
    select_population_sample,
    verify_manifest_file,
    write_auditor_package,
)
from changepop.github_client import GitHubClient

M1_FIXTURES_DIR = Path(__file__).parent / "fixtures" / "m1"


def _build_m4_fixture_transport():
    """Return an offline transport backed by recorded M1 JSON fixtures plus empty branch commits."""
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
        if parsed.path in routes:
            body = (M1_FIXTURES_DIR / routes[parsed.path]).read_bytes()
            return 200, {"content-type": "application/json"}, body
        if "/git/ref/" in parsed.path:
            return (
                404,
                {"content-type": "application/json"},
                b'{"message": "Not Found"}',
            )
        if parsed.path.endswith(("/commits", "/files", "/activity")):
            return 200, {"content-type": "application/json"}, b"[]"
        raise AssertionError(f"Unmapped offline fixture path: {parsed.path}")

    return transport


def _read_csv_matrix(csv_path: Path) -> list[list[str]]:
    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        return [list(row) for row in csv.reader(fh)]


def test_m4_xlsx_sheets_and_csv_parity_without_sample(tmp_path: Path) -> None:
    """Verify XLSX sheet names without Sample and 1:1 cell parity between XLSX sheets and CSVs."""
    client = GitHubClient(token="tok", transport=_build_m4_fixture_transport())
    rows, exceptions, completeness, run_log = collect_population_and_exceptions(
        client=client,
        repo_slug="acme/sample-service",
        from_date="2026-03-01",
        to_date="2026-03-15",
    )

    written = write_auditor_package(
        output_dir=tmp_path,
        population_rows=rows,
        exception_rows=exceptions,
        completeness=completeness,
    )

    assert "sample_csv" not in written
    assert not (tmp_path / "sample.csv").exists()

    sheets = read_xlsx_sheets(written["xlsx"])
    assert list(sheets.keys()) == [
        "Population",
        "Exceptions",
        "Completeness",
        "Methodology",
    ]

    assert sheets["Population"] == _read_csv_matrix(written["population_csv"])
    assert sheets["Exceptions"] == _read_csv_matrix(written["exceptions_csv"])
    assert sheets["Completeness"] == _read_csv_matrix(written["completeness_csv"])
    assert sheets["Methodology"] == _read_csv_matrix(written["methodology_csv"])


def test_m4_xlsx_sheets_and_reproducible_sampling_with_seed(tmp_path: Path) -> None:
    """Verify --sample-size and --seed include the Sample sheet/CSV and reproduce identical samples."""
    client = GitHubClient(token="tok", transport=_build_m4_fixture_transport())
    rows, exceptions, completeness, run_log = collect_population_and_exceptions(
        client=client,
        repo_slug="acme/sample-service",
        from_date="2026-03-01",
        to_date="2026-03-15",
    )
    assert len(rows) == 2

    out_a = tmp_path / "with_sample_a"
    written_a = write_auditor_package(
        output_dir=out_a,
        population_rows=rows,
        exception_rows=exceptions,
        completeness=completeness,
        sample_size=1,
        seed="auditor-2026-seed",
    )

    assert "sample_csv" in written_a
    assert written_a["sample_csv"].is_file()

    sheets_a = read_xlsx_sheets(written_a["xlsx"])
    assert list(sheets_a.keys()) == [
        "Population",
        "Exceptions",
        "Completeness",
        "Sample",
        "Methodology",
    ]
    assert sheets_a["Sample"] == _read_csv_matrix(written_a["sample_csv"])
    assert len(sheets_a["Sample"]) == 2  # 1 header row + 1 sampled row
    assert sheets_a["Sample"][1] in sheets_a["Population"][1:]

    # Same seed and size reproduce the exact same sample
    sample_1 = select_population_sample(rows, sample_size=1, seed="auditor-2026-seed")
    sample_2 = select_population_sample(rows, sample_size=1, seed="auditor-2026-seed")
    assert sample_1 == sample_2

    sample_full_1 = select_population_sample(rows, sample_size=2, seed="seed-alpha")
    sample_full_2 = select_population_sample(rows, sample_size=2, seed="seed-alpha")
    assert sample_full_1 == sample_full_2
    assert {r.number for r in sample_full_1} == {101, 103}

    # Validation errors when only one of sample_size or seed is passed, or size is out of bounds
    with pytest.raises(ValueError, match="Both --sample-size and --seed"):
        write_auditor_package(
            output_dir=tmp_path / "invalid_1",
            population_rows=rows,
            exception_rows=exceptions,
            completeness=completeness,
            sample_size=1,
            seed=None,
        )

    with pytest.raises(ValueError, match="Both --sample-size and --seed"):
        write_auditor_package(
            output_dir=tmp_path / "invalid_2",
            population_rows=rows,
            exception_rows=exceptions,
            completeness=completeness,
            sample_size=None,
            seed="only-seed",
        )

    with pytest.raises(ValueError, match="cannot exceed population size"):
        select_population_sample(rows, sample_size=3, seed="seed")

    with pytest.raises(ValueError, match="positive integer"):
        select_population_sample(rows, sample_size=0, seed="seed")


def test_m4_completeness_limits_and_methodology_pbc_text(tmp_path: Path) -> None:
    """Verify Completeness states force-push & audit-log limits, Methodology is PBC-ready, and forbidden terminology is never used."""
    client = GitHubClient(token="tok", transport=_build_m4_fixture_transport())
    rows, exceptions, completeness, run_log = collect_population_and_exceptions(
        client=client,
        repo_slug="acme/sample-service",
        from_date="2026-03-01",
        to_date="2026-03-15",
    )

    written = write_auditor_package(
        output_dir=tmp_path,
        population_rows=rows,
        exception_rows=exceptions,
        completeness=completeness,
        sample_size=1,
        seed="pbc-seed",
        run_log=run_log,
    )

    comp_text = written["completeness_csv"].read_text(encoding="utf-8")
    for limit_key in (
        "force_push_history",
        "audit_log_events",
        "direct_push_landings",
        "approvals_as_of_merge",
        "dismissed_approvals",
        "checks_as_of_window_end",
        "current_state_fields",
        "team_membership",
        "api_listing_caps",
        "organization_scope",
    ):
        assert f"limit,{limit_key}," in comp_text, limit_key
    assert "audit log" in comp_text
    # Run-dependent data is kept out of Completeness and lives in the run log instead
    assert "/repos/acme/sample-service/pulls" not in comp_text
    assert "closed_prs_inspected" not in comp_text
    run_text = written["run_log_csv"].read_text(encoding="utf-8")
    assert "/repos/acme/sample-service/pulls" in run_text
    assert "closed_prs_inspected" in run_text

    meth_text = written["methodology_csv"].read_text(encoding="utf-8")
    assert f"changepop v{__version__}" in meth_text
    assert "acme/sample-service" in meth_text
    assert "2026-03-01" in meth_text
    assert "2026-03-15" in meth_text
    assert "https://api.github.com" in meth_text
    assert "pbc-seed" in meth_text
    # S8 decisions stated plainly, naming the policy setting that changes them
    assert "Dismissed approvals never count." in meth_text
    assert "Approvals given before later commits were pushed to the pull request still count by default." in meth_text
    assert "require_approval_on_latest_commit: true in policy.yaml" in meth_text

    forbidden_term = "sig" + "nature"
    for file_path in written.values():
        if file_path.suffix in (".csv", ".json"):
            content_lower = file_path.read_text(encoding="utf-8").lower()
            assert forbidden_term not in content_lower

    src_dir = Path(__file__).resolve().parent.parent / "src" / "changepop"
    for py_file in src_dir.glob("*.py"):
        assert forbidden_term not in py_file.read_text(encoding="utf-8").lower()


def test_m4_byte_identical_repeated_runs_and_manifest_verify_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Running the same command twice over a closed window produces byte-identical outputs and passes hash-verify."""
    clock_values = iter(["2026-04-01T10:00:00Z", "2026-04-02T22:45:19Z"])

    def _patched_init(self, token=None, transport=None, clock=None, rate_limit_mode="wait"):
        chosen_clock = next(clock_values, "2026-04-03T00:00:00Z")
        self._token = token
        self._transport = _build_m4_fixture_transport()
        self._clock = lambda: chosen_clock
        self.rate_limit_mode = rate_limit_mode
        self.api_calls = []

    monkeypatch.setattr(GitHubClient, "__init__", _patched_init)
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")

    run1_dir = tmp_path / "run1"
    run2_dir = tmp_path / "run2"

    cli_args_base = [
        "github",
        "--repo",
        "acme/sample-service",
        "--from",
        "2026-03-01",
        "--to",
        "2026-03-15",
        "--sample-size",
        "1",
        "--seed",
        "seed-repro-99",
    ]

    assert main([*cli_args_base, "-o", str(run1_dir)]) == 0
    assert main([*cli_args_base, "-o", str(run2_dir)]) == 0

    expected_filenames = [
        "changepop.xlsx",
        "completeness.csv",
        "completeness.json",
        "exceptions.csv",
        "manifest.json",
        "methodology.csv",
        "population.csv",
        "sample.csv",
    ]
    run_filenames = ["run_log.csv", "run_log.json", "run_manifest.json"]

    assert sorted(p.name for p in run1_dir.iterdir()) == sorted(expected_filenames + run_filenames)
    assert sorted(p.name for p in run2_dir.iterdir()) == sorted(expected_filenames + run_filenames)

    for fname in expected_filenames:
        bytes_1 = (run1_dir / fname).read_bytes()
        bytes_2 = (run2_dir / fname).read_bytes()
        assert bytes_1 == bytes_2, f"File {fname} differed across repeated runs"
    # The run log records when each run happened, so it is expected to differ
    assert (run1_dir / "run_log.json").read_bytes() != (run2_dir / "run_log.json").read_bytes()

    # Verify manifest structure
    manifest_data = json.loads((run1_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest_data["tool_name"] == "changepop"
    assert manifest_data["tool_version"] == __version__
    assert manifest_data["hash_algorithm"] == "sha256"
    assert manifest_data["parameters"]["repository"] == "acme/sample-service"
    assert manifest_data["parameters"]["sample_size"] == 1
    assert manifest_data["parameters"]["seed"] == "seed-repro-99"
    assert sorted(manifest_data["files"].keys()) == [
        f for f in expected_filenames if f != "manifest.json"
    ]
    run_manifest = json.loads((run1_dir / "run_manifest.json").read_text(encoding="utf-8"))
    assert sorted(run_manifest["files"].keys()) == ["run_log.csv", "run_log.json"]

    # CLI verify and hash-verify commands pass on untouched outputs
    assert main(["verify", str(run1_dir)]) == 0
    assert main(["hash-verify", str(run2_dir / "manifest.json")]) == 0

    # Tampering with a file causes verify to fail with exit code 1
    (run1_dir / "population.csv").write_text("tampered,data\n", encoding="utf-8")
    assert main(["verify", str(run1_dir)]) == 1
    ok, messages = verify_manifest_file(run1_dir / "manifest.json")
    assert ok is False
    assert any("population.csv" in m and "SHA-256 mismatch" in m for m in messages)

    # Deleting a listed file causes verify to fail with exit code 1
    (run2_dir / "exceptions.csv").unlink()
    assert main(["verify", str(run2_dir)]) == 1
    ok_missing, msg_missing = verify_manifest_file(run2_dir / "manifest.json")
    assert ok_missing is False
    assert any("exceptions.csv" in m and "missing" in m for m in msg_missing)
