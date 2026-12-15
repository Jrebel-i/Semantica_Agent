"""Business-only rules, logical filters and explicitly selected grouping roles."""

import re
import unicodedata
from datetime import date

_RULE_SQL = re.compile(
    r"\b(?:select|from|where|join|insert|update|delete|drop|union|alter|create)\b"
    r"|\b(?:sum|count|avg|min|max|agg|round|cast|coalesce)\s*\("
    r"|[a-zA-Z_]\w*\.[a-zA-Z_]\w*|[=<>]|[\w)]\s*[-−+*/×÷^]\s*[\w(]",
    re.I,
)


# Mask calendar literals before matching Unicode arithmetic in business prose.
_CALENDAR_DATE = re.compile(r"(?<!\d)\d{4}([/-])(?:0?[1-9]|1[0-2])\1(?:0?[1-9]|[12]\d|3[01])(?!\d)")


def _text_values(value, path):
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, list):
        for i, item in enumerate(value):
            yield from _text_values(item, f"{path}[{i}]")
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _text_values(item, f"{path}.{key}")


class DimensionPaths:
    """Resolve local bindings first, then one directed default hop, before proof filtering."""

    def __init__(self, bindings, joins):
        self.local = {}
        self.retired = set()
        self.edges = {}
        for binding in bindings:
            if not all(isinstance(binding.get(k), str) for k in ("dataset", "concept_ref")):
                continue
            key = (binding["dataset"], binding["concept_ref"])
            if "deprecated" in binding:
                self.retired.add(key)
                continue
            alias = str(binding.get("role_alias", "default"))
            self.local.setdefault(key, []).append((alias, (binding["ref"],)))
        for join in joins:
            if (
                join.get("is_default_join") is True
                and "deprecated" not in join
                and all(isinstance(join.get(k), str) for k in ("from", "to"))
            ):
                self.edges.setdefault(join["from"], []).append((join["ref"], join["to"]))

    def choices(self, dataset, dimension, role):
        if not isinstance(dataset, str):
            return []
        paths = self.local.get((dataset, dimension)) or [
            (alias, (edge, *refs))
            for edge, target in self.edges.get(dataset, ())
            for alias, refs in self.local.get((target, dimension), ())
        ]
        return [(alias, refs) for alias, refs in paths if role is None or alias == role]


def check_extensions(doc, concepts, datasets, metrics, paths, issues):
    from .validator import _UNSAFE_SQL_RE, ValidationIssue, _valid_predicate, logical_fields

    def error(path, code, message):
        issues.append(ValidationIssue(path, "SEMANTIC_" + code, message))

    for i, rule in enumerate(doc.get("rules", [])):
        path = f"rules[{i}]"
        for j, concept in enumerate(rule["concept_refs"]):
            if concept not in concepts:
                error(f"{path}.concept_refs[{j}]", "UNKNOWN_CONCEPT_REF", "关联概念不存在")
        for field, value in _text_values(rule, path):
            text = _CALENDAR_DATE.sub(" ", unicodedata.normalize("NFKC", value))
            if _RULE_SQL.search(text):
                error(field, "RULE_FORBIDDEN_EXPRESSION", "业务规则不能包含表列、SQL 或计算公式")
        for key in ("effective_from", "effective_to"):
            if key in rule:
                try:
                    date.fromisoformat(rule[key])
                except ValueError:
                    error(f"{path}.{key}", "INVALID_DATE", "生效日期无效")
        if rule.get("effective_from", "") > rule.get("effective_to", "9999-12-31"):
            error(path + ".effective_to", "INVALID_DATE", "截止日期早于生效日期")

    for i, segment in enumerate(doc.get("segments", [])):
        path = f"segments[{i}]"
        dataset = datasets.get(segment["dataset"])
        pred = segment["filter_predicate"]
        fields = logical_fields(pred)
        if not dataset:
            error(path + ".dataset", "UNKNOWN_DATASET", "筛选切片的数据集不存在")
        elif (
            _UNSAFE_SQL_RE.search(pred)
            or not _valid_predicate(pred)
            or not fields
            or not isinstance(dataset.get("fields"), dict)
            or fields - dataset["fields"].keys()
        ):
            error(
                path + ".filter_predicate",
                "INVALID_PREDICATE",
                "请用本数据集的逻辑字段编写筛选条件",
            )

    for i, metric in enumerate(doc.get("metrics", [])):
        path = f"metrics[{i}]"
        if "deprecated" in metric:
            continue
        if "dimension_roles" in metric or "unit" in metric:
            for j, predicate in enumerate(metric.get("required_filters", [])):
                if not _valid_predicate(predicate) or not logical_fields(predicate):
                    error(
                        f"{path}.required_filters[{j}]",
                        "INVALID_PREDICATE",
                        "必选条件应为逻辑字段比较",
                    )
        selected = metric.get("dimension_roles", {})
        dimensions = metric.get("supported_dimensions", [])
        if selected.keys() - set(dimensions):
            error(path + ".dimension_roles", "INVALID_ROLE", "只能为已声明的分组维度指定角色")
        for j, dim in enumerate(dimensions):
            fld = f"{path}.supported_dimensions[{j}]"
            role = selected.get(dim)
            if metric["scope"] == "derived":
                used = {
                    _effective_role(metrics.get(ref, {}), dim, paths)
                    for ref in metric["depends_on_metrics"]
                }
                if len(used) != 1 or (role is not None and role not in used):
                    error(fld, "ROLE_REQUIRED", "派生指标与各依赖须选择一致的维度角色")
                continue
            choices = paths.choices(metric["dataset"], dim, role)
            if not choices and (metric["dataset"], dim) in paths.retired:
                error(fld, "DEPRECATED_REF", "分组维度没有有效绑定")
            if len(choices) > 1:
                error(fld, "ROLE_REQUIRED", "该维度存在多条匹配路径，请明确角色并保留唯一路径")
            elif role and not choices:
                error(fld, "INVALID_ROLE", "该数据集未绑定所选维度角色")


def _effective_role(metric, dimension, paths):
    selection = metric.get("dimension_roles")
    role = selection.get(dimension) if isinstance(selection, dict) else None
    choices = paths.choices(metric.get("dataset"), dimension, role)
    return choices[0][0] if len(choices) == 1 else None
