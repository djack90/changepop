"""Read-only authentication token resolution for GitHub API access."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


class AuthError(RuntimeError):
    """Raised when no GitHub authentication token can be resolved."""


def find_gh_executable(env: dict[str, str] | None = None, cwd: Path | None = None) -> str | None:
    """Locate the GitHub CLI on PATH without ever picking it up from the working directory.

    On Windows, Python before 3.12 has shutil.which() search the current directory first, so a
    gh.cmd or gh.exe planted in a client's repository would run instead of the real gh. This
    looks only in PATH entries, skips empty or '.' entries and any entry that is the working
    directory itself, and requires the file to be executable.
    """
    source_env = env if env is not None else os.environ
    path_value = source_env.get("PATH", "")
    work_dir = (cwd or Path.cwd()).resolve()
    if sys.platform == "win32":
        exts = [e for e in source_env.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(os.pathsep) if e]
        names = [f"gh{ext.lower()}" for ext in exts]
    else:
        names = ["gh"]

    for entry in path_value.split(os.pathsep):
        entry = entry.strip().strip('"')
        if not entry or entry == ".":
            continue
        directory = Path(entry)
        if not directory.is_absolute():
            continue  # relative PATH entries resolve against the working directory
        try:
            if directory.resolve() == work_dir:
                continue
        except OSError:
            continue
        for name in names:
            candidate = directory / name
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
    return None


def resolve_github_token(env: dict[str, str] | None = None) -> str:
    """Resolve a GitHub token from GITHUB_TOKEN, GH_TOKEN, or the gh CLI.

    Order of precedence:
    1. GITHUB_TOKEN environment variable
    2. GH_TOKEN environment variable
    3. `gh auth token` CLI command (gh found on PATH only, never in the working directory)
    """
    source_env = env if env is not None else os.environ

    for var_name in ("GITHUB_TOKEN", "GH_TOKEN"):
        token = source_env.get(var_name, "").strip()
        if token:
            return token

    gh_path = find_gh_executable(None if env is None else {**os.environ, **env})
    if gh_path:
        try:
            proc = subprocess.run(
                [gh_path, "auth", "token"],
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
            if proc.returncode == 0:
                token = proc.stdout.strip()
                if token:
                    return token
        except (OSError, subprocess.SubprocessError):
            pass

    raise AuthError(
        "No GitHub token found. Set GITHUB_TOKEN or authenticate with `gh auth login`."
    )
