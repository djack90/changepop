# changepop

Produce a complete, reproducible change-management population from GitHub for **SOC 2 Type II (`CC8.1`)** and **ISO 27001 (`A.8.32`)** audits in a single local command.

`changepop` queries the GitHub REST API (strictly read-only `GET` requests to `https://api.github.com`), collects every pull request merged into a repository's default branch and every change that landed on it without a pull request in the audit window, flags control exceptions using declarative YAML rules, and identifies AI-assisted changes (`yes (<detector_id>: <evidence>)` or `unknown`) with verifiable evidence.

---

## Five-Minute Path: Install to Auditor XLSX

### 1. Install with `pipx`

Requires Python 3.10 or newer and [pipx](https://pipx.pypa.io/).

```bash
pipx install changepop
```

To install from a checkout of this repository instead, run this in the repository folder:

```bash
pipx install .
```

### 2. Authenticate

`changepop` uses the first GitHub token it finds, in this order:
1. `GITHUB_TOKEN` environment variable
2. `GH_TOKEN` environment variable
3. Existing GitHub CLI session (`gh auth token`, with `gh` found on your `PATH`, never in the current folder)

It uses whichever token it finds as-is. It only ever sends `GET` requests to `https://api.github.com`, so it never needs write access, but a `gh` login usually carries write scopes such as `repo`. To limit what the token can do, create a [fine-grained personal access token](https://github.com/settings/personal-access-tokens/new) with only the permissions below and pass it as `GITHUB_TOKEN`.

### Minimum token permissions

Fine-grained token, read-only, scoped to the repositories (or organization) you are collecting:

| Permission | Level | Used for |
| :--- | :--- | :--- |
| Repository: Metadata | Read | Repository details and organization repository list |
| Repository: Contents | Read | Default-branch activity log, commits, comparisons, git notes |
| Repository: Pull requests | Read | Pull requests, their commits, files and reviews |
| Repository: Checks | Read | Check runs |
| Repository: Commit statuses | Read | Commit statuses |
| Organization: Members | Read | Only when `policy.yaml` lists approver teams |

For public repositories a token is still needed for the rate limit, but it needs no extra permissions.

```bash
gh auth login
```

### 3. Run Against a Public Repository (`cli/cli`)

Collect every change to `trunk` in [`cli/cli`](https://github.com/cli/cli) for the window `2026-03-01` through `2026-03-07`:

```bash
changepop github --repo cli/cli --from 2026-03-01 --to 2026-03-07 -o ./evidence_cli
```

Output:

```text
Collected 33 change(s) (33 merged PRs, 0 direct pushes, 11 AI-assisted) for cli/cli (base=trunk, window=2026-03-01..2026-03-07).
Exceptions flagged: 0 (evidence_cli/exceptions.csv)
Population CSV: evidence_cli/population.csv
Completeness CSV & JSON: evidence_cli/completeness.csv, evidence_cli/completeness.json
Methodology CSV: evidence_cli/methodology.csv
Auditor XLSX workbook: evidence_cli/changepop.xlsx
Integrity manifest (SHA-256): evidence_cli/manifest.json
Run log, differs between runs (216 API calls, 0 post-window item(s)): evidence_cli/run_log.json, evidence_cli/run_log.csv (hashes in evidence_cli/run_manifest.json)
```

Real rows from `evidence_cli/population.csv`:

| repository | change_type | number | title | author | merged_by | merged_at | approvers | final_check_status | ai_assisted |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `cli/cli` | `pull_request` | `12821` | Set COPILOT_GH env var when launching Copilot CLI | `devm33` | `babakks` | `2026-03-02T15:34:20Z` | `BagToad@2026-03-02T15:11:35Z; babakks@2026-03-02T15:26:28Z` | `SUCCESS` | `yes (copilot_trailer: commit=351df5b9d1f7 trailer='Co-authored-by: Copilot <223556219+Copilot@users.noreply.github.com>')` |
| `cli/cli` | `pull_request` | `12836` | Fix extension install error message showing raw struct instead of owner/repo | `Copilot` | `williammartin` | `2026-03-05T11:28:54Z` | `BagToad@2026-03-04T17:17:01Z` | `SUCCESS` | `yes (copilot_bot_author: author=Copilot; copilot_branch_prefix: branch=copilot/fix-gh-review-lab-error-message)` |
| `cli/cli` | `pull_request` | `12797` | chore(deps): bump actions/upload-artifact from 6 to 7 | `dependabot[bot]` | `BagToad` | `2026-03-02T16:23:04Z` | `BagToad@2026-03-02T16:22:07Z` | `SUCCESS` | `unknown` |

### 4. Run with Auditor-Provided Sampling (`pallets/click`)

Sample selection belongs to the auditor. When the auditor provides a sample size and seed, pass `--sample-size` and `--seed` to include the `Sample` sheet in `changepop.xlsx` and generate `sample.csv`:

```bash
changepop github --repo pallets/click --from 2026-08-01 --to 2026-10-25 --sample-size 5 --seed SOC2-2026 -o ./evidence_click
```

Output:

```text
Collected 16 change(s) (16 merged PRs, 0 direct pushes, 0 AI-assisted) for pallets/click (base=main, window=2026-08-01..2026-10-25).
Exceptions flagged: 9 (evidence_click/exceptions.csv)
Population CSV: evidence_click/population.csv
Completeness CSV & JSON: evidence_click/completeness.csv, evidence_click/completeness.json
Sample CSV (5 item(s), seed='SOC2-2026'): evidence_click/sample.csv
Methodology CSV: evidence_click/methodology.csv
Auditor XLSX workbook: evidence_click/changepop.xlsx
Integrity manifest (SHA-256): evidence_click/manifest.json
Run log, differs between runs (106 API calls, 0 post-window item(s)): evidence_click/run_log.json, evidence_click/run_log.csv (hashes in evidence_click/run_manifest.json)
```

### 5. Run Across an Entire GitHub Organization (`--org`)

Build one combined population across every repository in a GitHub organization, with `repository` (`OWNER/NAME`) as the first column:

```bash
changepop github --org pallets --from 2026-08-01 --to 2026-10-25 -o ./evidence_pallets_org
```

### 6. Verify Output File Integrity (`changepop verify`)

Every run produces `manifest.json` (tool and Python versions, exact parameters, rule/detector/policy file hashes, and a SHA-256 integrity hash of every evidence file) and `run_manifest.json` (hashes of the run log). Anyone can verify that the package files have not been modified:

```bash
changepop verify ./evidence_click
```

```text
Verified 7 file(s) in evidence_click/manifest.json: all SHA-256 integrity checks passed.
Verified 2 run-log file(s) in evidence_click/run_manifest.json: all SHA-256 integrity checks passed.
```

---

## What Is Inside the Auditor Package

| File / Sheet | Description |
| :--- | :--- |
| `changepop.xlsx` | Workbook containing sheets `Population`, `Exceptions`, `Completeness`, `Sample` (when `--sample-size` and `--seed` are passed), and `Methodology`. |
| `population.csv` | Complete change-management population (`repository`, `change_type`, `number`, `commit_sha`, `title`, `url`, `author`, `merged_by`, `merged_at`, `approvers`, `final_check_status`, `ticket`, `emergency`, `ai_assisted`, `exceptions`). |
| `exceptions.csv` | Every flagged exception row with its control mappings (`SOC2:CC8.1`, `ISO27001:A.8.32`) and plain-English `explain` text. |
| `completeness.csv` & `completeness.json` | Facts about the audit window only: scope, filters applied, window counts (pull requests merged, default-branch landings, direct pushes, force pushes), where landing times came from, and the stated completeness limits. |
| `sample.csv` | Simple random sample of population rows (written only when `--sample-size` and `--seed` are provided). |
| `methodology.csv` | Copy-paste-ready PBC response narrative and methodology sections: what was queried, how approvals are judged, and with which tool version. |
| `manifest.json` | SHA-256 hashes of every file above, the tool and Python versions, the exact parameters, and the SHA-256 of every rule, detector and policy file used. |
| `run_log.json` & `run_log.csv` | **Run-dependent, expected to differ between runs.** The full log of API calls with timestamps, paging counts, and activity after the window end (later reviews, check re-runs) that was left out of the evidence. |
| `run_manifest.json` | SHA-256 hashes of the two run-log files, tied to the `manifest.json` they were written with. |

In the CSV files, any cell that begins with `=`, `+`, `-`, `@`, a tab or a carriage return is prefixed with an apostrophe so a spreadsheet shows it as text instead of running it as a formula (PR titles are written by anyone who can open a pull request). `changepop.xlsx` keeps the original text; it stores every cell as plain text.

### Reproducibility

Re-running the same command over a closed window, minutes or months later, reproduces `population.csv`, `exceptions.csv`, `completeness.*`, `methodology.csv`, `sample.csv`, `changepop.xlsx` and `manifest.json` byte for byte, as long as the tool version, Python version and rule, detector and policy files are the same, and nothing about the window itself was edited on GitHub afterwards (Completeness lists the fields read as they are today under `current_state_fields`). Activity after the window end never changes those files; it goes to the run log.

---

## Rate Limits and Long Runs

A token gets 5,000 GitHub API requests per hour ([GitHub's rate limits](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api)). The number of requests grows with the number of changes, plus paging back through pull requests and activity from today to the window start. In our runs on `cli/cli`:
- 216 requests for one week in 2026 (33 changes)
- 129 for one week in 2023 (14 changes)
- over 1,000 for one quarter (233 changes)

A 12-month audit period, and especially an `--org` run, can therefore need more than an hour of quota.

When the limit is reached, `--on-rate-limit` decides what happens:

- `wait` (default): changepop prints when the limit resets, waits until then (using GitHub's clock, not your computer's), and carries on with the same request. Secondary limits without a reset time wait 1 minute, then twice as long each time, and give up after 5 waits on one request. Real output, from a run without a token (limit 60 per hour):
  ```text
  GitHub API rate limit reached (60 of 60 requests used this hour, resource 'core'). Waiting 52 min 45 s, until 2026-11-08 16:07:23 UTC (18:07:23 your local time), then resuming automatically (wait 1 of at most 5 for this request). Press Ctrl+C to stop instead; nothing is written until collection finishes.
  ```
- `stop`: changepop exits with code 1 and says when GitHub allows requests again. Use this in scheduled jobs that must not run for hours.

Either way, **no evidence files are written unless collection finished**. If collection stops early (rate limit with `stop`, a network error, Ctrl+C), the command exits non-zero, says `Collection did not finish, so no evidence files were written.`, and leaves the output folder as it was. If that folder already holds a package from an earlier run, the message says so. Each rate-limit wait is recorded in `run_log.csv`.

## How Far Back Direct-Push Detection Reaches

Direct pushes and landing times come from GitHub's repository activity log ([List repository activities](https://docs.github.com/en/rest/repos/repos#list-repository-activities)). GitHub's documentation does not say how long that log is kept.

Measured on 2026-11-08, the oldest activity entry was from **2023-03-07** on every repository checked: `cli/cli`, `pallets/click`, `rails/rails`, `microsoft/vscode`, `golang/go`, `python/cpython`, `kubernetes/kubernetes` and `nodejs/node`. Those repositories were created between 2008 and 2019, so the log appears to start on that date rather than covering a fixed number of months. Today it reaches back about 44 months, longer than a typical 6 to 12 month audit period.

Every run checks whether the log reaches back past the window start:

- **When it does**, landing times are exact. Completeness records `landing_time_source: repository_activity_log`. Example: `cli/cli` for 2023-03-13 to 2023-03-19.
- **When it doesn't**, changepop falls back to the default branch's first-parent commit history. Completeness records `landing_time_source: first_parent_commit_date`, and Methodology states the limits: a commit created before the window but pushed during it is missed, a commit created in the window but pushed later is included, and commits pushed together appear as separate rows. Example: `cli/cli` for 2023-02-20 to 2023-02-26.

Because GitHub does not promise how long it keeps the log, running changepop during the audit period (for example, once a quarter) as well as at its end keeps exact landing times on record even if GitHub shortens the log later.

---

## Organization Policy (`policy.yaml`)

Configure organization-specific rules in `policy.yaml` using plain-English keys:

```yaml
default_branch: ""
allowed_approvers:
  users: []
  teams: []
emergency_label: "emergency"
ticket_pattern: "([A-Z][A-Z0-9]+-\\d+|#\\d+)"
require_approval_on_latest_commit: false
```

---

## Declarative Rules (`rules/*.yaml`) & AI Detectors (`detectors/ai/*.yaml`)

Rules and AI detectors are pure YAML files with zero code execution:
- **Built-in Exception Rules (`rules/`)**:
  - `no_approval`: Change merged with no valid pre-merge approval from an eligible reviewer other than the author.
  - `self_approved`: Change self-approved or self-merged without independent review.
  - `approved_after_merge`: Approval submitted after the pull request was merged (within the window).
  - `direct_push`: A change that landed on the default branch without a merged pull request into it. One row per landing (one push or one merge), timed by when it landed, from GitHub's repository activity log.
  - `no_review_ai_assisted`: AI-assisted change merged without independent approval from a different person.
- **How approvals are judged**: as of the merge. Each reviewer's latest approve or request-changes review submitted before the merge decides; a review submitted after the merge never removes an earlier approval. Dismissed approvals never count. Approvals given before later commits were pushed still count by default; set `require_approval_on_latest_commit: true` in `policy.yaml` to count only approvals of the final commit.
- **Built-in AI Detectors (`detectors/ai/`)**:
  - `claude_code_trailer`, `copilot_trailer`, `aider_trailer`, `copilot_bot_author`, `devin_bot_author`, `copilot_branch_prefix`, `git_ai_notes` (`refs/notes/ai`), `agent_trace_record` (`.agent-trace/`).
  - The `ai_assisted` value is strictly `"yes (<detector_id>: <evidence>)"` or `"unknown"` — never `"no"` or `"human"`, because the absence of a signal does not prove a human wrote the code.

Every rule and detector ships with a positive and a negative fixture (hand-written GitHub API responses) under `tests/fixtures/` and is verified offline via `pytest -v`. CI fails if a rule or detector is added without both. Each detector's `source` field links to the public documentation or real commits the pattern was verified against.
