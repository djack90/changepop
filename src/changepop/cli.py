"""Command-line interface for changepop."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Sequence

from changepop import APP_NAME, __version__
from changepop.auth import AuthError, resolve_github_token
from changepop.collector import (
    collect_org_population_and_exceptions,
    collect_population_and_exceptions,
)
from changepop.detectors import default_detectors_dir, load_detectors
from changepop.exporter import (
    validate_sample_args,
    verify_manifest_file,
    write_auditor_package,
)
from changepop.github_client import RATE_LIMIT_MODES, GitHubClient, GitHubClientError
from changepop.policy import load_policy
from changepop.rules import default_rules_dir, load_rules


def build_parser() -> argparse.ArgumentParser:
    """Construct the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog=APP_NAME,
        description=(
            "Produce a complete, reproducible change-management population "
            "from GitHub for SOC 2 Type II (CC8.1) and ISO 27001 (A.8.32)."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    gh_parser = subparsers.add_parser(
        "github",
        help="Collect merged pull request population, exceptions, and auditor package from GitHub.",
    )
    scope_group = gh_parser.add_mutually_exclusive_group(required=True)
    scope_group.add_argument(
        "--repo",
        default=None,
        help="Target single repository in OWNER/NAME format (e.g. cli/cli).",
    )
    scope_group.add_argument(
        "--org",
        default=None,
        help="Target GitHub organization name to collect across all repositories (e.g. pallets).",
    )
    gh_parser.add_argument(
        "--from",
        dest="from_date",
        required=True,
        help="Audit window start date (inclusive, YYYY-MM-DD in UTC).",
    )
    gh_parser.add_argument(
        "--to",
        dest="to_date",
        required=True,
        help="Audit window end date (inclusive, YYYY-MM-DD in UTC).",
    )
    gh_parser.add_argument(
        "--policy",
        default=None,
        help="Path to organization policy.yaml (defaults to ./policy.yaml if present).",
    )
    gh_parser.add_argument(
        "--rules-dir",
        default=None,
        help="Path to directory of rule YAML files (defaults to ./rules).",
    )
    gh_parser.add_argument(
        "--detectors-dir",
        default=None,
        help="Path to directory of AI detector YAML files (defaults to ./detectors/ai).",
    )
    gh_parser.add_argument(
        "--sample-size",
        type=int,
        default=None,
        help="Number of population rows to select by simple random sampling (requires --seed).",
    )
    gh_parser.add_argument(
        "--seed",
        type=str,
        default=None,
        help="Seed for reproducible simple random sample selection (requires --sample-size).",
    )
    gh_parser.add_argument(
        "--output-dir",
        "-o",
        default=".",
        help="Directory where changepop.xlsx, CSVs, completeness.json, and manifest.json will be written.",
    )
    gh_parser.add_argument(
        "--on-rate-limit",
        choices=RATE_LIMIT_MODES,
        default="wait",
        help=(
            "What to do when GitHub's API rate limit is reached: 'wait' (default) prints when the "
            "limit resets, waits, and resumes; 'stop' exits with an error saying when it resets. "
            "Either way, no files are written unless collection finishes."
        ),
    )

    verify_parser = subparsers.add_parser(
        "verify",
        aliases=["hash-verify", "verify-manifest"],
        help="Verify SHA-256 integrity hashes recorded in manifest.json (and run_manifest.json when present).",
    )
    verify_parser.add_argument(
        "target",
        nargs="?",
        default=".",
        help="Path to manifest.json or directory containing manifest.json (defaults to '.').",
    )
    verify_parser.add_argument(
        "--manifest",
        "-m",
        default=None,
        help="Explicit path to manifest.json file.",
    )

    return parser


def _describe_source(flag: str, given: str | None, default_dir: Path, packaged_name: str) -> str:
    if given:
        return f"{flag} {given}"
    if not default_dir.is_absolute():
        return f"default: ./{default_dir.as_posix()} in the working directory"
    return f"default: {packaged_name} packaged with changepop"


def _not_written_note(out_dir: Path) -> str:
    note = "Collection did not finish, so no evidence files were written."
    if (out_dir / "manifest.json").exists():
        note += f" The files already in {out_dir} are from an earlier run and were left unchanged."
    return note


def run_github_command(args: argparse.Namespace) -> int:
    """Execute the `changepop github` subcommand.

    Nothing is written until collection has finished. If collection stops early (rate limit
    with --on-rate-limit stop, a network or API error, Ctrl+C), the command exits non-zero,
    says so, and leaves the output directory as it was.
    """
    validate_sample_args(args.sample_size, args.seed)

    policy_path = Path(args.policy) if args.policy else None
    rules_dir = Path(args.rules_dir) if args.rules_dir else None
    detectors_dir = Path(args.detectors_dir) if args.detectors_dir else None

    policy = load_policy(policy_path)
    rules = load_rules(rules_dir)
    detectors = load_detectors(detectors_dir)
    if args.policy:
        policy_source = f"--policy {args.policy}"
    elif policy.source_path:
        policy_source = "default: ./policy.yaml in the working directory"
    else:
        policy_source = "none: built-in defaults"
    invocation = {
        "policy_source": policy_source,
        "rules_source": _describe_source("--rules-dir", args.rules_dir, default_rules_dir(), "rules"),
        "detectors_source": _describe_source(
            "--detectors-dir", args.detectors_dir, default_detectors_dir(), "detectors/ai"
        ),
    }
    token = resolve_github_token()
    client = GitHubClient(token=token, rate_limit_mode=args.on_rate_limit)
    out_dir = Path(args.output_dir)

    try:
        if args.org:
            rows, exceptions, completeness, run_log = collect_org_population_and_exceptions(
                client=client,
                org_name=args.org,
                from_date=args.from_date,
                to_date=args.to_date,
                policy=policy,
                rules=rules,
                detectors=detectors,
                reconcile_direct_pushes=True,
                evaluate_ai=True,
            )
        else:
            rows, exceptions, completeness, run_log = collect_population_and_exceptions(
                client=client,
                repo_slug=args.repo,
                from_date=args.from_date,
                to_date=args.to_date,
                policy=policy,
                rules=rules,
                detectors=detectors,
                reconcile_direct_pushes=True,
                evaluate_ai=True,
            )
    except KeyboardInterrupt:
        print(f"\nStopped by Ctrl+C. {_not_written_note(out_dir)}", file=sys.stderr)
        return 130
    except (RuntimeError, ValueError) as exc:
        print(f"Error: {exc}\n{_not_written_note(out_dir)}", file=sys.stderr)
        return 1

    written = write_auditor_package(
        output_dir=out_dir,
        population_rows=rows,
        exception_rows=exceptions,
        completeness=completeness,
        policy=policy,
        rules=rules,
        detectors=detectors,
        sample_size=args.sample_size,
        seed=args.seed,
        run_log=run_log,
        invocation=invocation,
    )

    print(
        f"Collected {len(rows)} change(s) ({completeness.counts.merged_pr_count} merged PRs, "
        f"{completeness.counts.direct_push_count} direct pushes, "
        f"{completeness.counts.ai_assisted_count} AI-assisted) for {completeness.repository} "
        f"(base={completeness.default_branch}, window={completeness.window_from}..{completeness.window_to})."
    )
    print(f"Exceptions flagged: {len(exceptions)} ({written['exceptions_csv']})")
    print(f"Population CSV: {written['population_csv']}")
    print(f"Completeness CSV & JSON: {written['completeness_csv']}, {written['completeness_json']}")
    if "sample_csv" in written:
        print(
            f"Sample CSV ({args.sample_size} item(s), seed={args.seed!r}): {written['sample_csv']}"
        )
    print(f"Methodology CSV: {written['methodology_csv']}")
    print(f"Auditor XLSX workbook: {written['xlsx']}")
    print(f"Integrity manifest (SHA-256): {written['manifest_json']}")
    print(
        f"Run log, differs between runs ({len(run_log.api_calls)} API calls, "
        f"{len(run_log.post_window_activity)} post-window item(s)): {written['run_log_json']}, "
        f"{written['run_log_csv']} (hashes in {written['run_manifest_json']})"
    )
    return 0


def run_verify_command(args: argparse.Namespace) -> int:
    """Execute the `changepop verify` / `changepop hash-verify` subcommand."""
    manifest_target = Path(args.manifest) if args.manifest else Path(args.target)
    ok, messages = verify_manifest_file(manifest_target)
    if ok:
        for msg in messages:
            print(msg)
        return 0

    for msg in messages:
        print(f"Error: {msg}", file=sys.stderr)
    return 1


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "github":
            return run_github_command(args)
        if args.command in ("verify", "hash-verify", "verify-manifest"):
            return run_verify_command(args)
    except (AuthError, GitHubClientError, ValueError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
