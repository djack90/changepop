"""Declarative YAML rules engine (zero code execution)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from changepop.models import ExceptionRow, PopulationRow

REQUIRED_RULE_KEYS = {"id", "title", "controls", "when", "explain"}

ALLOWED_RULE_FIELDS = {
    "repository",
    "change_type",
    "number",
    "commit_sha",
    "title",
    "url",
    "author",
    "merged_by",
    "merged_at",
    "approvers",
    "final_check_status",
    "ticket",
    "emergency",
    "base_branch",
    "valid_approval_count",
    "is_self_approved",
    "has_post_merge_approval",
    "post_merge_approvers",
    "ai_assisted",
    "ai_evidence",
}

ALLOWED_RULE_OPERATORS = {
    "equals",
    "not_equals",
    "gt",
    "gte",
    "lt",
    "lte",
    "in",
    "not_in",
}

_TEMPLATE_VAR_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")


@dataclass(frozen=True)
class RuleDefinition:
    """Validated declarative exception rule loaded from YAML."""

    id: str
    title: str
    controls: tuple[str, ...]
    when: dict[str, Any]
    explain: str
    source_path: str = ""


def rule_referenced_fields(rule: RuleDefinition) -> set[str]:
    """Every row field a rule reads: the fields in its 'when' clause and the {placeholders} in 'explain'."""

    def walk(node: Any) -> set[str]:
        found: set[str] = set()
        if isinstance(node, dict):
            for key, value in node.items():
                found |= walk(value) if key in ("all", "any") else {key}
        elif isinstance(node, list):
            for item in node:
                found |= walk(item)
        return found

    return walk(rule.when) | set(_TEMPLATE_VAR_RE.findall(rule.explain))


def _validate_when_clause(when_obj: Any, source: str) -> None:
    if not isinstance(when_obj, dict) or not when_obj:
        raise ValueError(f"Rule {source}: 'when' must be a non-empty mapping.")

    for key, cond in when_obj.items():
        if key in ("all", "any"):
            if not isinstance(cond, list) or not cond:
                raise ValueError(
                    f"Rule {source}: '{key}' combinator must be a non-empty list of mappings."
                )
            for sub in cond:
                _validate_when_clause(sub, source)
            continue

        if key not in ALLOWED_RULE_FIELDS:
            raise ValueError(
                f"Rule {source}: unknown field {key!r} in 'when'. "
                f"Allowed fields: {', '.join(sorted(ALLOWED_RULE_FIELDS))}"
            )

        if isinstance(cond, dict):
            if not cond:
                raise ValueError(
                    f"Rule {source}: operator mapping for field {key!r} cannot be empty."
                )
            for op, op_val in cond.items():
                if op not in ALLOWED_RULE_OPERATORS:
                    raise ValueError(
                        f"Rule {source}: unsupported operator {op!r} on field {key!r}. "
                        f"Allowed operators: {', '.join(sorted(ALLOWED_RULE_OPERATORS))}"
                    )
                if op in ("in", "not_in") and not isinstance(op_val, list):
                    raise ValueError(
                        f"Rule {source}: operator {op!r} on field {key!r} requires a list."
                    )
        elif not isinstance(cond, (str, int, float, bool)):
            raise ValueError(
                f"Rule {source}: condition for field {key!r} must be a scalar or operator mapping."
            )


def parse_rule_yaml(data: Any, source_path: str = "<memory>") -> RuleDefinition:
    """Validate a parsed YAML mapping and return a RuleDefinition."""
    if not isinstance(data, dict):
        raise ValueError(f"Rule {source_path} must be a YAML mapping.")

    missing = REQUIRED_RULE_KEYS - set(data.keys())
    if missing:
        raise ValueError(
            f"Rule {source_path} is missing required field(s): {', '.join(sorted(missing))}"
        )

    extra = set(data.keys()) - REQUIRED_RULE_KEYS
    if extra:
        raise ValueError(
            f"Rule {source_path} has unknown field(s): {', '.join(sorted(extra))}"
        )

    rule_id = str(data["id"] or "").strip()
    title = str(data["title"] or "").strip()
    explain = str(data["explain"] or "").strip()
    if not rule_id or not title or not explain:
        raise ValueError(
            f"Rule {source_path}: 'id', 'title', and 'explain' must be non-empty strings."
        )

    controls_raw = data["controls"]
    if not isinstance(controls_raw, list) or not controls_raw:
        raise ValueError(
            f"Rule {source_path}: 'controls' must be a non-empty list of control IDs."
        )
    controls = tuple(str(c).strip() for c in controls_raw if str(c).strip())
    if not controls:
        raise ValueError(
            f"Rule {source_path}: 'controls' must contain at least one non-empty string."
        )

    when_obj = data["when"]
    _validate_when_clause(when_obj, source_path)

    # Validate explain template placeholders reference only allowed fields
    for match in _TEMPLATE_VAR_RE.finditer(explain):
        var_name = match.group(1)
        if var_name not in ALLOWED_RULE_FIELDS:
            raise ValueError(
                f"Rule {source_path}: explain template references unknown field {{{var_name}}}."
            )

    return RuleDefinition(
        id=rule_id,
        title=title,
        controls=controls,
        when=when_obj,
        explain=explain,
        source_path=source_path,
    )


def default_rules_dir() -> Path:
    """Locate the default rules/ directory relative to CWD or package source tree."""
    cwd_rules = Path("rules")
    if cwd_rules.is_dir():
        return cwd_rules
    pkg_rules = Path(__file__).resolve().parent / "rules"
    if pkg_rules.is_dir():
        return pkg_rules
    repo_root_rules = Path(__file__).resolve().parent.parent.parent / "rules"
    return repo_root_rules


def load_rules(rules_dir: Path | None = None) -> list[RuleDefinition]:
    """Load and validate all *.yaml rule files from rules_dir, sorted by rule id."""
    target_dir = rules_dir if rules_dir is not None else default_rules_dir()
    if not target_dir.is_dir():
        raise ValueError(f"Rules directory not found: {target_dir}")

    yaml_files = sorted(
        list(target_dir.glob("*.yaml")) + list(target_dir.glob("*.yml"))
    )
    if not yaml_files:
        raise ValueError(f"No rule YAML files found in {target_dir}")

    rules: list[RuleDefinition] = []
    seen_ids: set[str] = set()
    for file_path in yaml_files:
        raw = yaml.safe_load(file_path.read_text(encoding="utf-8"))
        rule = parse_rule_yaml(raw, source_path=str(file_path))
        if rule.id in seen_ids:
            raise ValueError(f"Duplicate rule id {rule.id!r} in {file_path}")
        seen_ids.add(rule.id)
        rules.append(rule)

    rules.sort(key=lambda r: r.id)
    return rules


def _evaluate_field_condition(actual: Any, expected: Any) -> bool:
    if not isinstance(expected, dict):
        return actual == expected

    for op, target in expected.items():
        if op == "equals" and not (actual == target):
            return False
        elif op == "not_equals" and not (actual != target):
            return False
        elif op == "gt" and not (actual is not None and actual > target):
            return False
        elif op == "gte" and not (actual is not None and actual >= target):
            return False
        elif op == "lt" and not (actual is not None and actual < target):
            return False
        elif op == "lte" and not (actual is not None and actual <= target):
            return False
        elif op == "in" and not (actual in target):
            return False
        elif op == "not_in" and not (actual not in target):
            return False
    return True


def matches_when(when_obj: dict[str, Any], row_context: dict[str, Any]) -> bool:
    """Evaluate a declarative 'when' mapping against a row's field dictionary."""
    for key, cond in when_obj.items():
        if key == "all":
            if not all(matches_when(sub, row_context) for sub in cond):
                return False
        elif key == "any":
            if not any(matches_when(sub, row_context) for sub in cond):
                return False
        else:
            actual = row_context.get(key)
            if not _evaluate_field_condition(actual, cond):
                return False
    return True


def render_explain(template: str, row_context: dict[str, Any]) -> str:
    """Safely substitute {field_name} placeholders without executing expressions."""
    def _replace(match: re.Match[str]) -> str:
        field_name = match.group(1)
        val = row_context.get(field_name, "")
        return "" if val is None else str(val)

    return _TEMPLATE_VAR_RE.sub(_replace, template)


def evaluate_rules_for_population(
    rows: list[PopulationRow],
    rules: list[RuleDefinition],
) -> tuple[list[PopulationRow], list[ExceptionRow]]:
    """Evaluate all rules across population rows, returning updated rows and ExceptionRows."""
    updated_rows: list[PopulationRow] = []
    exceptions: list[ExceptionRow] = []

    for row in rows:
        context = row.to_rule_context()
        triggered_ids: list[str] = []

        for rule in rules:
            if matches_when(rule.when, context):
                triggered_ids.append(rule.id)
                explanation = render_explain(rule.explain, context)
                exceptions.append(
                    ExceptionRow(
                        repository=row.repository,
                        rule_id=rule.id,
                        rule_title=rule.title,
                        controls="; ".join(rule.controls),
                        change_type=row.change_type,
                        number=row.number,
                        commit_sha=row.commit_sha,
                        title=row.title,
                        url=row.url,
                        author=row.author,
                        merged_by=row.merged_by,
                        merged_at=row.merged_at,
                        ticket=row.ticket,
                        emergency=row.emergency,
                        ai_assisted=row.ai_assisted,
                        explain=explanation,
                    )
                )

        updated_rows.append(
            row.with_exceptions("; ".join(triggered_ids))
        )

    return updated_rows, exceptions
