"""Business identity for matching native assets and checking edited revisions."""

import re
from datetime import date

from semantica_agent.modules.semantics.native import Invalid
from semantica_agent.modules.semantics.scoped import DIALECTS, parse

from .evidence_identity import overlaps
from .feedback import digest
from .formula_syntax import split_top_level_assignment


def formula_identity(rule):
    return (
        rule.business_domain,
        rule.object,
        rule.applicable_scope,
        rule.formula,
        rule.unit,
        rule.precision,
        rule.grain,
        sorted(rule.conditions),
        sorted(rule.exceptions),
        rule.assertion,
    )


def rule_identity(p):
    return (
        p["scope"],
        p["description"],
        p.get("effective_from"),
        p.get("effective_to"),
        sorted(p["concept_refs"]),
        sorted(p.get("conditions", [])),
        sorted(p.get("exceptions", [])),
    )


def scenario_identity(p):
    return (
        p["description"],
        sorted(p.get("concept_refs", [])),
        sorted(sorted(g["metrics"]) for g in p["metric_groups"]),
        sorted(p.get("overview_metrics", [])),
    )


def asset_identity(asset):
    p = asset.payload
    if asset.kind == "rule":
        identity = rule_identity(p)
    elif asset.kind == "scenario":
        identity = (
            p["description"],
            sorted(p.get("concept_refs", [])),
            [(g["name"], sorted(g["metrics"])) for g in p["metric_groups"]],
            sorted(p.get("overview_metrics", [])),
        )
    elif asset.kind == "pending_metric":
        identity = (
            p["business_formula"],
            p.get("unit"),
            p.get("scope"),
            sorted(p.get("depends_on_metrics", [])),
        )
    elif asset.kind == "metric":
        identity = (
            p["expression"],
            p.get("description"),
            p.get("unit"),
            p.get("scope"),
            p.get("model"),
            asset.dataset,
            sorted(p.get("required_filters", [])),
            p.get("metric_variants", []),
            sorted(p.get("depends_on_metrics", [])),
            sorted(p.get("supported_dimensions", [])),
            p.get("dimension_roles", {}),
            sorted(p.get("segments", [])),
            sorted(p.get("blocked_dialects", [])),
            p.get("time_dimension"),
        )
    elif asset.kind == "concept":
        identity = (
            (p.get("description") or "").strip(),
            p.get("type"),
            p.get("extends"),
        )
    else:
        return None
    return digest(asset.kind, asset.ref, identity)


def window(asset):
    """Recover only a complete scope recorded by the planner, never guess from prose."""
    p = asset.payload
    if asset.kind == "rule":
        return p.get("effective_from"), p.get("effective_to")
    scope = (
        p.get("scope", "")
        if asset.kind == "pending_metric"
        else (p.get("description") or "").split("\n")[-1]
    )
    parts = (scope or "").split(" · ")
    if len(parts) != 7:
        return None, None
    try:
        return tuple(
            None if value == default else date.fromisoformat(value).isoformat()
            for value, default in zip(parts[-2:], ("起始不限", "截止不限"), strict=True)
        )
    except ValueError:
        return None, None


def applicable(rule, asset):
    return overlaps(rule.effective_from, rule.effective_to, *window(asset))


_BASIS = re.compile(
    r"不含税|含税|税前|税后|净额|毛额|含退款|扣除退款|退款(?:计入|排除)|gross|net|tax(?:ed)?", re.I
)


def same_metric(rule, asset, scope, assets):
    p = asset.payload
    if (
        p.get("unit") != rule.unit
        or p.get("metric_variants")
        or p.get("depends_on_metrics")
        or sorted(p.get("required_filters", [])) != sorted(rule.conditions)
        or rule.exceptions
        or not asset.dataset
        or p.get("blocked_dialects")
    ):
        return False
    description = p.get("description") or ""
    if description.endswith("\n" + scope):
        original = description.removesuffix("\n" + scope)
        orig_lhs, orig_rhs = split_top_level_assignment(original)
        rule_lhs, rule_rhs = split_top_level_assignment(rule.assertion)
        basis_left = orig_rhs if orig_lhs else original
        basis_right = rule_rhs if rule_lhs else rule.assertion
        if set(_BASIS.findall(basis_left)) != set(_BASIS.findall(basis_right)):
            return False
        if original.partition("，")[2] != rule.assertion.partition("，")[2]:
            return False
    else:
        if set(_BASIS.findall(description)) != set(_BASIS.findall(rule.assertion)):
            return False
        if (
            rule.effective_from
            or rule.effective_to
            or len(description.split("\n")[-1].split(" · ")) == 7
        ):
            return False
        dataset = assets["dataset:" + asset.dataset].payload
        if dataset.get("grain") and dataset["grain"] != [rule.grain]:
            return False
        # A free-form description cannot establish an unmentioned scope, object or precision.
        if any(
            value not in description and value not in (dataset["name"], asset.dataset)
            for value in (rule.object, rule.applicable_scope)
        ):
            return False
        if (
            rule.precision != "不适用"
            and p.get("precision") != rule.precision
            and not re.search(rf"(?<![0-9.]){re.escape(rule.precision)}(?![0-9.])", description)
        ):
            return False
    _, expression = split_top_level_assignment(rule.formula)
    try:
        for dialect in DIALECTS:
            formula = parse(expression, dialect, "formula")
            sql = p["expression"]["sql"]
            if expression != sql and formula != parse(sql, dialect, "expression"):
                return False
        return True
    except Invalid:
        return False
