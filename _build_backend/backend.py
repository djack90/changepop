"""PEP 517 / PEP 660 build backend with zero external dependencies (stdlib only).

Works on Python 3.10+: `tomllib` only exists from 3.11, so on 3.10 the backend uses
`tomli` when it happens to be installed, and otherwise a small built-in reader that
understands the subset of TOML this project's pyproject.toml uses.
"""

from __future__ import annotations

import ast
import base64
import hashlib
import re
import zipfile
from pathlib import Path
from typing import Any

try:  # Python 3.11+
    import tomllib as _toml  # type: ignore[import-not-found]
except ModuleNotFoundError:  # Python 3.10
    try:
        import tomli as _toml  # type: ignore[import-not-found,no-redef]
    except ModuleNotFoundError:
        _toml = None  # type: ignore[assignment]


_TABLE_RE = re.compile(r"^\[([A-Za-z0-9_.\-]+)\]$")
_KEY_RE = re.compile(r'^("?)([A-Za-z0-9_\-]+)\1\s*=\s*(.*)$')


def _strip_comment(line: str) -> str:
    """Remove a trailing # comment that is not inside a quoted string."""
    out: list[str] = []
    quote = ""
    for ch in line:
        if quote:
            out.append(ch)
            if ch == quote:
                quote = ""
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch == "#":
            break
        out.append(ch)
    return "".join(out).strip()


def _parse_value(raw: str) -> Any:
    raw = raw.strip()
    if raw in ("true", "false"):
        return raw == "true"
    if raw.startswith("{") and raw.endswith("}"):
        result: dict[str, Any] = {}
        body = raw[1:-1].strip()
        for part in _split_top_level(body):
            key, _, val = part.partition("=")
            result[key.strip().strip('"')] = _parse_value(val)
        return result
    if raw.startswith("[") and raw.endswith("]"):
        body = raw[1:-1].strip()
        return [_parse_value(p) for p in _split_top_level(body) if p.strip()]
    if raw.startswith("'") and raw.endswith("'"):
        return raw[1:-1]
    if raw.startswith('"') and raw.endswith('"'):
        return ast.literal_eval(raw)
    if re.fullmatch(r"-?\d+", raw):
        return int(raw)
    raise ValueError(f"Unsupported TOML value in pyproject.toml: {raw!r}")


def _split_top_level(body: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    quote = ""
    current: list[str] = []
    for ch in body:
        if quote:
            current.append(ch)
            if ch == quote:
                quote = ""
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append("".join(current).strip())
            current = []
            continue
        current.append(ch)
    tail = "".join(current).strip()
    if tail:
        parts.append(tail)
    return parts


def parse_minimal_toml(text: str) -> dict[str, Any]:
    """Parse the TOML subset used by pyproject.toml (tables, strings, arrays, inline tables)."""
    data: dict[str, Any] = {}
    table: dict[str, Any] = data
    pending_key = ""
    pending_val: list[str] = []
    for raw_line in text.splitlines():
        line = _strip_comment(raw_line)
        if pending_key:
            pending_val.append(line)
            joined = " ".join(pending_val)
            if joined.count("[") == joined.count("]"):
                table[pending_key] = _parse_value(joined)
                pending_key, pending_val = "", []
            continue
        if not line:
            continue
        table_match = _TABLE_RE.match(line)
        if table_match:
            table = data
            for part in table_match.group(1).split("."):
                table = table.setdefault(part, {})
            continue
        key_match = _KEY_RE.match(line)
        if not key_match:
            raise ValueError(f"Unsupported line in pyproject.toml: {raw_line!r}")
        key, value = key_match.group(2), key_match.group(3).strip()
        if value.startswith("[") and value.count("[") != value.count("]"):
            pending_key, pending_val = key, [value]
            continue
        table[key] = _parse_value(value)
    if pending_key:
        raise ValueError(f"Unterminated array for key {pending_key!r} in pyproject.toml")
    return data


def load_pyproject(path: Path = Path("pyproject.toml")) -> dict[str, Any]:
    """Load pyproject.toml with tomllib/tomli when available, else the built-in reader."""
    if _toml is not None:
        with path.open("rb") as fh:
            return _toml.load(fh)
    return parse_minimal_toml(path.read_text(encoding="utf-8"))


def _load_project() -> dict[str, Any]:
    return load_pyproject()["project"]


def _dist_info_name(name: str, version: str) -> str:
    norm = name.replace("-", "_")
    return f"{norm}-{version}.dist-info"


def _build_metadata_text(proj: dict[str, Any]) -> str:
    lines = [
        "Metadata-Version: 2.1",
        f"Name: {proj['name']}",
        f"Version: {proj['version']}",
        f"Summary: {proj.get('description', '')}",
        "License: MIT",
        f"Requires-Python: {proj.get('requires-python', '>=3.10')}",
    ]
    for dep in proj.get("dependencies", []):
        lines.append(f"Requires-Dist: {dep}")

    readme_field = proj.get("readme")
    if isinstance(readme_field, str) and Path(readme_field).is_file():
        lines.append("Description-Content-Type: text/markdown")
        lines.append("")
        lines.append(Path(readme_field).read_text(encoding="utf-8"))
        return "\n".join(lines)

    return "\n".join(lines) + "\n"


def _build_wheel_text() -> str:
    return (
        "Wheel-Version: 1.0\n"
        "Generator: changepop-pep517\n"
        "Root-Is-Purelib: true\n"
        "Tag: py3-none-any\n"
    )


def _build_entry_points_text(proj: dict[str, Any]) -> str:
    scripts = proj.get("scripts", {})
    if not scripts:
        return ""
    lines = ["[console_scripts]"]
    for k, v in scripts.items():
        lines.append(f"{k} = {v}")
    return "\n".join(lines) + "\n"


def _record_line(arcname: str, data: bytes) -> str:
    digest = hashlib.sha256(data).digest()
    b64 = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return f"{arcname},sha256={b64},{len(data)}"


def _write_wheel(
    wheel_directory: str,
    editable: bool = False,
) -> str:
    proj = _load_project()
    name = proj["name"].replace("-", "_")
    version = proj["version"]
    dist_info = _dist_info_name(name, version)
    wheel_name = f"{name}-{version}-py3-none-any.whl"
    wheel_path = Path(wheel_directory) / wheel_name

    files: list[tuple[str, bytes]] = []
    src_root = Path("src").resolve()

    if editable:
        pth_content = (str(src_root) + "\n").encode("utf-8")
        files.append((f"{name}.pth", pth_content))
    else:
        for file_path in sorted(src_root.rglob("*")):
            if file_path.is_file() and "__pycache__" not in file_path.parts:
                rel = file_path.relative_to(src_root).as_posix()
                files.append((rel, file_path.read_bytes()))
        rules_root = Path("rules")
        if rules_root.is_dir():
            for rule_file in sorted(rules_root.rglob("*.y*ml")):
                if rule_file.is_file():
                    rel = rule_file.relative_to(rules_root).as_posix()
                    files.append((f"changepop/rules/{rel}", rule_file.read_bytes()))
        detectors_root = Path("detectors")
        if detectors_root.is_dir():
            for det_file in sorted(detectors_root.rglob("*.y*ml")):
                if det_file.is_file():
                    rel = det_file.relative_to(detectors_root).as_posix()
                    files.append((f"changepop/detectors/{rel}", det_file.read_bytes()))

    files.append((f"{dist_info}/METADATA", _build_metadata_text(proj).encode("utf-8")))
    files.append((f"{dist_info}/WHEEL", _build_wheel_text().encode("utf-8")))
    license_path = Path("LICENSE")
    if license_path.is_file():
        files.append((f"{dist_info}/LICENSE", license_path.read_bytes()))
    ep_text = _build_entry_points_text(proj)
    if ep_text:
        files.append((f"{dist_info}/entry_points.txt", ep_text.encode("utf-8")))

    record_lines = [_record_line(arc, content) for arc, content in files]
    record_arc = f"{dist_info}/RECORD"
    record_lines.append(f"{record_arc},,")
    files.append((record_arc, ("\n".join(record_lines) + "\n").encode("utf-8")))

    with zipfile.ZipFile(wheel_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arc, content in files:
            zf.writestr(arc, content)

    return wheel_name


def get_requires_for_build_wheel(config_settings: dict[str, Any] | None = None) -> list[str]:
    return []


def get_requires_for_build_editable(config_settings: dict[str, Any] | None = None) -> list[str]:
    return []


def prepare_metadata_for_build_wheel(
    metadata_directory: str, config_settings: dict[str, Any] | None = None
) -> str:
    proj = _load_project()
    dist_info = _dist_info_name(proj["name"], proj["version"])
    target = Path(metadata_directory) / dist_info
    target.mkdir(parents=True, exist_ok=True)
    (target / "METADATA").write_text(_build_metadata_text(proj), encoding="utf-8")
    (target / "WHEEL").write_text(_build_wheel_text(), encoding="utf-8")
    license_path = Path("LICENSE")
    if license_path.is_file():
        (target / "LICENSE").write_bytes(license_path.read_bytes())
    ep_text = _build_entry_points_text(proj)
    if ep_text:
        (target / "entry_points.txt").write_text(ep_text, encoding="utf-8")
    return dist_info


prepare_metadata_for_build_editable = prepare_metadata_for_build_wheel


def build_wheel(
    wheel_directory: str,
    config_settings: dict[str, Any] | None = None,
    metadata_directory: str | None = None,
) -> str:
    return _write_wheel(wheel_directory, editable=False)


def build_editable(
    wheel_directory: str,
    config_settings: dict[str, Any] | None = None,
    metadata_directory: str | None = None,
) -> str:
    return _write_wheel(wheel_directory, editable=True)
