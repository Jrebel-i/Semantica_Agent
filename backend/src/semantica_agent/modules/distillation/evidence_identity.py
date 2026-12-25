"""S16 identities for authorized source spans and separately verified business rules."""

import hashlib
import json
from datetime import date
from functools import lru_cache
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator

from semantica_agent.modules.documents.review import (
    is_clean_overview_boilerplate,
    is_clean_variant_boilerplate,
)
from semantica_agent.modules.documents.statements import (
    is_clean_field_source_row,
    is_clean_navigation_preview_row,
    is_clean_table_source_line,
    is_metric_title_scope,
    is_observed_distribution_header,
    is_observed_distribution_rows,
    is_verified_provenance_text,
    restricted,
    table_cells,
)

from .formula_syntax import (
    looks_like_aggregate,
    split_top_level_assignment,
    valid_verbatim_aggregate,
)

_SOURCE = ("project_id", "doc_id", "version_id", "parser_version", "section_id")


def _fingerprint(version: str, fields: dict) -> str:
    payload = json.dumps(
        [version, fields], ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def evidence_fingerprint(anchor: dict, text: str) -> str:
    """The caller verifies the frozen source and supplies its exact original span."""
    source = {k: anchor.get(k) for k in _SOURCE}
    if any(not isinstance(v, str) or not v.strip() for v in (*source.values(), text)):
        raise ValueError("缺少证据来源或原文")
    first, last = anchor.get("start_line"), anchor.get("end_line")
    if type(first) is not int or type(last) is not int or not 1 <= first <= last:
        raise ValueError("证据行范围无效")
    start, end = anchor.get("start_offset"), anchor.get("end_offset")
    if (start, end) != (None, None) and not (
        first == last
        and type(start) is int
        and type(end) is int
        and 0 <= start < end
        and end - start == len(text)
    ):
        raise ValueError("证据偏移无效")
    source.update(
        start_line=first,
        end_line=last,
        start_offset=start,
        end_offset=end,
        text_sha256=hashlib.sha256(text.encode()).hexdigest(),
    )
    return _fingerprint("evidence-v1", source)


_UNKNOWN = {
    "?",
    "？",
    "-",
    "未知",
    "不明",
    "不详",
    "未定",
    "待定",
    "待核实",
    "待确认",
    "未明确",
    "未知范围",
    "范围未知",
    "范围不明",
    "未提供",
    "未说明",
    "未指定",
    "未核实",
    "待核对",
    "n/a",
    "unknown",
    "null",
    "tbd",
    "unspecified",
}


def _known(value: object) -> bool:
    return (
        isinstance(value, str)
        and any(c.isprintable() and not c.isspace() for c in value)
        and value.strip().casefold() not in _UNKNOWN
    )


def _specific(value: object) -> bool:
    return _known(value) and value.strip() != "不适用"


def _summary_matches(summary: str, text: str, source_kind: str | None) -> bool:
    summary, text = summary.strip(), text.strip()
    return summary == text or (
        source_kind == "OVERVIEW_BOILERPLATE"
        and text.startswith("# ")
        and summary == text[2:].strip()
    )


def classify(
    mention: dict,
    text: str,
    *,
    source_kind=None,
    table_header=None,
    section_title=None,
    next_line=None,
    variant_title=None,
    source_titles=None,
) -> tuple[str, str]:
    """Only an unambiguous S04 background/skip pair can leave the denominator."""
    if (
        source_kind
        in (
            "NAVIGATION_PREVIEW",
            "PROVENANCE",
            "OBSERVED_DISTRIBUTION",
            "FIELD_SOURCE",
            "OVERVIEW_BOILERPLATE",
            "VARIANT_BOILERPLATE",
        )
        and _known(text)
        and (
            source_kind != "NAVIGATION_PREVIEW"
            or is_clean_navigation_preview_row(text, table_header)
        )
        and (source_kind != "PROVENANCE" or is_verified_provenance_text(text))
        and (
            source_kind != "OBSERVED_DISTRIBUTION"
            or (
                is_observed_distribution_rows(text, table_header)
                or (is_observed_distribution_header(text) and table_header == text)
            )
        )
        and (
            source_kind != "FIELD_SOURCE"
            or is_clean_field_source_row(text, table_header)
            or is_clean_table_source_line(text, section_title)
        )
        and (
            source_kind != "OVERVIEW_BOILERPLATE"
            or is_clean_overview_boilerplate([{"text": line} for line in text.splitlines()], text)
        )
        and (
            source_kind != "VARIANT_BOILERPLATE"
            or is_clean_variant_boilerplate(
                [{"text": text}],
                text,
                next_line=next_line,
                variant_title=variant_title,
            )
        )
        and mention.get("triage_category") == "SKIP_DISTILL"
        and mention.get("mention_role") == "note"
        and mention.get("statement_type") == "skip"
        and not any(
            mention.get(k)
            for k in (
                "effective_from",
                "effective_to",
                "conditions",
                "exceptions",
                "unresolved_terms",
            )
        )
        and isinstance(mention.get("summary_claim"), str)
        and _summary_matches(mention["summary_claim"], text, source_kind)
        and (
            mention.get("applicable_scope") in (None, "")
            or (
                isinstance(mention.get("applicable_scope"), str)
                and (
                    not restricted(mention["applicable_scope"], reference=True)
                    or (
                        source_kind
                        in ("FIELD_SOURCE", "VARIANT_BOILERPLATE", "OVERVIEW_BOILERPLATE")
                        and is_metric_title_scope(
                            mention["applicable_scope"],
                            source_titles=frozenset(source_titles or ()),
                        )
                    )
                )
            )
        )
    ):
        reason = (
            "经核验的导航预览，不生成结构化规则"
            if source_kind == "NAVIGATION_PREVIEW"
            else "经核验的观测频次或分布样本，不生成结构化规则"
            if source_kind == "OBSERVED_DISTRIBUTION"
            else "经核验的物理字段或来源表清单，不生成结构化规则"
            if source_kind == "FIELD_SOURCE"
            else "经核验的指标概览模板说明，不生成结构化规则"
            if source_kind == "OVERVIEW_BOILERPLATE"
            else "经核验的口径变体固定结构，不生成结构化规则"
            if source_kind == "VARIANT_BOILERPLATE"
            else "经核验的来源与置信度元信息，不生成结构化规则"
        )
        return "EXCLUDED", reason
    kind, role = mention.get("triage_category"), mention.get("mention_role")
    background = kind in ("SCENARIO_CONTEXT", "SKIP_DISTILL")
    substantive = role in ("primary_def", "boundary_patch", "enum_dict", "formula")
    if (background and substantive) or (kind == "DEFINITIONAL" and role in ("context", "note")):
        return "CONFLICTED", "提及分类与角色不一致，需回读原文"
    if background and mention.get("statement_type") in ("process", "reference", "skip", "scenario"):
        return "PENDING", "需核对原文与陈述去向"
    if not all(_specific(mention.get(k)) for k in ("business_domain", "applicable_scope")):
        return "PENDING", "业务域或适用范围待核实"
    if (
        kind == "DISCUSSION_OR_TEMPORAL"
        or mention.get("effective_from")
        or mention.get("effective_to")
    ):
        return "PENDING", "需核实讨论结论和生效区间"
    if kind == "DEFINITIONAL" or substantive:
        return "PENDING", "定义、公式、枚举或边界需核实"
    if not background or role not in ("context", "note"):
        return "PENDING", "提及分类或角色待核实"
    if not _known(text) or mention.get("unresolved_terms"):
        return "PENDING", "原文或子概念待核实"
    context = (
        text,
        mention["applicable_scope"],
        mention.get("summary_claim", ""),
        mention.get("statement_type", ""),
    )
    if (
        mention.get("conditions")
        or mention.get("exceptions")
        or any(not isinstance(value, str) or (value and restricted(value)) for value in context)
    ):
        return "PENDING", "可能含限制、时效或引用，需核实"
    if kind == "SKIP_DISTILL":
        return "EXCLUDED", "来源标注跳过蒸馏，未发现需复核的限定"
    return "EXCLUDED", "仅为场景背景，未发现需复核的限定"


_Label = Annotated[str, Field(min_length=1, max_length=256)]
_Clause = Annotated[str, Field(min_length=1, max_length=2000)]
_Date = Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")]


class Rule(BaseModel):
    """Verified context. Null endpoints explicitly denote unbounded inclusive dates."""

    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True, frozen=True)

    target: _Label
    display_label: _Label | None = None
    business_domain: _Label
    object: _Label
    applicable_scope: _Label
    effective_from: _Date | None
    effective_to: _Date | None
    statement_type: Literal["definition", "formula", "enum", "filter", "boundary", "exception"]
    assertion: _Clause
    formula: _Clause | None
    unit: _Label
    precision: _Label
    grain: _Label
    conditions: list[_Clause] = Field(max_length=64)
    exceptions: list[_Clause] = Field(max_length=64)

    @field_validator("target", "business_domain", "object", "applicable_scope")
    @classmethod
    def trim_subject(cls, value: str) -> str:
        return value.strip()

    @field_validator("conditions")
    @classmethod
    def trim_conditions(cls, values: list[str]) -> list[str]:
        return [v.strip() for v in values]

    @model_validator(mode="after")
    def verify_context(self) -> Self:
        context = (self.target, self.business_domain, self.object, self.applicable_scope)
        if not all(_specific(v) for v in context):
            raise ValueError("规则缺少目标、业务域、对象或适用范围")
        clauses = (
            self.assertion,
            self.unit,
            self.precision,
            self.grain,
            *self.conditions,
            *self.exceptions,
        )
        if not all(_known(v) for v in clauses):
            raise ValueError("规则含未核实内容")
        if (self.statement_type == "formula" or self.formula is not None) and not _specific(
            self.formula
        ):
            raise ValueError("公式未核实")
        start = date.fromisoformat(self.effective_from) if self.effective_from else date.min
        end = date.fromisoformat(self.effective_to) if self.effective_to else date.max
        if start > end:
            raise ValueError("规则有效期倒置")
        return self


class Narrative(BaseModel):
    """Non-computational claims never pass through Rule's measurement requirements."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    target: _Label
    display_label: _Label | None = None
    assertion: str = Field(min_length=1)
    statement_type: Literal["process", "reference", "skip", "scenario"]
    business_domain: str | None = None
    applicable_scope: str | None = None
    metric_names: list[_Label] = Field(default_factory=list, max_length=64)


Statement = Annotated[Narrative | Rule, Field(discriminator="statement_type")]
parse_statement = TypeAdapter(Statement).validate_python


def _public_name(statement: Statement) -> str:
    return statement.display_label or statement.target


def statement_data(rule: Statement) -> dict:
    return rule.model_dump(exclude={"display_label"} if rule.display_label is None else None)


def semantic_fingerprint(rule: Statement) -> str:
    return _fingerprint("semantic-v1", statement_data(rule))


_SUBJECT = (
    "target",
    "business_domain",
    "object",
    "applicable_scope",
    "statement_type",
    "conditions",
)
_ASSERTION = ("assertion", "formula", "unit", "precision", "grain", "exceptions")


def subject(rule: Rule) -> tuple:
    return tuple(getattr(rule, k) for k in _SUBJECT[:-1]) + (tuple(rule.conditions),)


def verified_aggregate_expression(rule: Rule) -> str | None:
    if rule.statement_type != "formula" or not rule.formula:
        return None
    return _cached_verified_aggregate(rule.formula, rule.target)


@lru_cache(maxsize=1024)
def _cached_verified_aggregate(formula: str, target: str) -> str | None:
    lhs, rhs = split_top_level_assignment(formula)
    if lhs not in (None, target) or not looks_like_aggregate(rhs):
        return None
    return rhs if valid_verbatim_aggregate(rhs) else None


def _bare_aggregate_surface(rule: Rule) -> str | None:
    rhs = verified_aggregate_expression(rule)
    if not rhs:
        return None
    text = rule.assertion
    table = text.startswith("|")
    if table:
        cells = table_cells(text, strict=True)
        if not text.endswith("|") or len(cells) != 2 or cells[0] not in ("汇总方式", "聚合方式"):
            return None
        text = cells[1]
    if text.startswith("`") and text.endswith("`") and text.count("`") == 2:
        text = text[1:-1]
    if text == rhs:
        return rhs
    lhs, expression = split_top_level_assignment(text)
    return rhs if not table and lhs == rule.target and expression == rhs else None


@lru_cache(maxsize=1024)
def _formula_rhs(formula: str) -> str:
    return split_top_level_assignment(formula)[1]


def equivalent_formula_surfaces(left: Statement, right: Statement) -> bool:
    if left.statement_type != "formula" or right.statement_type != "formula":
        return False
    if left.conditions or right.conditions or left.exceptions or right.exceptions:
        return False
    if subject(left) != subject(right) or any(
        getattr(left, k) != getattr(right, k)
        for k in ("effective_from", "effective_to", "unit", "precision", "grain")
    ):
        return False
    if (
        not left.formula
        or not right.formula
        or _formula_rhs(left.formula) != _formula_rhs(right.formula)
    ):
        return False
    expression = _bare_aggregate_surface(left)
    return expression is not None and expression == _bare_aggregate_surface(right)


def conflicts(left: Rule, right: Rule) -> bool:
    """Flag divergent assertions for review. ISO day strings compare chronologically."""
    if (
        isinstance(left, Narrative)
        or isinstance(right, Narrative)
        or subject(left) != subject(right)
    ):
        return False
    if not overlaps(
        left.effective_from, left.effective_to, right.effective_from, right.effective_to
    ):
        return False
    if equivalent_formula_surfaces(left, right):
        return False
    return any(getattr(left, k) != getattr(right, k) for k in _ASSERTION)


def overlaps(start, end, other_start, other_end):
    """ISO dates are inclusive. An absent endpoint is unbounded."""
    return not (
        (end and other_start and end < other_start) or (other_end and start and other_end < start)
    )
