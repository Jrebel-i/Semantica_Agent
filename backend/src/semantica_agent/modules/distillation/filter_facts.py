"""Row-level filter evidence, public wording and deterministic delivery checks."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from typing import Literal

import sqlglot
from pydantic import BaseModel, ConfigDict, model_validator
from sqlglot import exp

from semantica_agent.modules.semantics.topics import sha
from semantica_agent.semantic_audit.grounding import validate_public_content
from semantica_agent.semantic_audit.public_text import _DEFAULT_SCOPE_LABEL, unsafe_public_text

from .feedback import digest
from .topic_evidence import SourceSpan

FilterKind = Literal[
    "required",
    "default_freq",
    "default_adjustable",
    "default_unconfirmed",
    "exploratory",
    "example",
    "note_only",
]
_OPTIONAL = re.compile(r"可选(?:业务)?(?:筛选|过滤|条件)?|非固定|不固定|\boptional\b", re.I)
_MANDATORY = re.compile(
    r"必须|必选|必填|必需|强制|仅限|固定|\b(?:fixed|required|mandatory)\b", re.I
)


def filter_role(notes, fallback: FilterKind = "required") -> FilterKind:
    text = unicodedata.normalize("NFKC", "，".join(notes)).casefold()
    if fallback == "note_only":
        return fallback
    if re.search(r"(?<![不未])(?:可(?:以)?|允许)(?:取消|调整|切换|更改|修改)|adjustable", text):
        return "default_adjustable"
    if _OPTIONAL.search(text):
        return "exploratory"
    if "值仅示例" in text or text in ("示例", "example"):
        return "example"
    mandatory = _MANDATORY.search(
        re.sub(r"(?:是否|未确认|不确定)(?:为)?(?:固定|必须|必选|必填|必需|强制)", "", text)
    )
    frequency = re.search(r"频次|频率|\d\s*%|frequency", text)
    default_hint = re.search(r"默认|default", text) and "见示例说明" not in text
    if (frequency or default_hint) and not mandatory:
        return "default_unconfirmed"
    if mandatory and ("默认" in text or "default" in text or frequency):
        return "default_freq"
    return "required" if mandatory else fallback


_ROLE = re.compile(
    r"(?i:example|mandatory|required|fixed|optional)|"
    r"(?:业务)?(?:必须|必选|强制|固定|默认|可选)(?:筛选|条件|过滤|执行|范围)?|"
    r"仅限|非固定|可选业务(?:筛选|过滤|条件)|业务筛选\(不固定\)|不固定|(?:时间|日期)?筛选\(值仅示例\)|值仅为?示例|示例|参考|必需|必填"
)


def conflicting_filter_labels(notes):
    """A mandatory qualification cannot be erased by an illustrative label."""
    text = unicodedata.normalize("NFKC", ",".join(notes)).casefold()
    if not _MANDATORY.search(_OPTIONAL.sub("", text)):
        return False
    return bool(
        _OPTIONAL.search(text)
        or re.search(r"(?:^|[,;。])\s*(?:example|示例)(?:$|[,;。])|(?<!并非)值仅为?示例", text)
    )


def is_filter_role_label(value):
    return bool(_ROLE.fullmatch(unicodedata.normalize("NFKC", value.strip())))


_OPS = {exp.GT: ">", exp.GTE: ">=", exp.LT: "<", exp.LTE: "<=", exp.EQ: "=", exp.NEQ: "!="}


class FilterFact(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    fact_id: str
    predicate: str
    logical_predicate: str = ""
    field_name: str
    operator: str
    values: tuple[str, ...]
    kind: FilterKind
    notes: tuple[str, ...]
    substantive_notes: tuple[str, ...]
    is_placeholder: bool
    missing_condition_label: str | None = None
    spans: tuple[SourceSpan, ...] = ()
    public_field: str = ""
    knowledge_ref: str = ""

    @model_validator(mode="before")
    @classmethod
    def _restore_arrays(cls, values):
        if isinstance(values, dict):
            values = values.copy()
            for key in ("values", "notes", "substantive_notes", "spans"):
                if isinstance(values.get(key), list):
                    values[key] = tuple(values[key])
        return values

    @property
    def executable(self):
        return self.kind in ("required", "default_freq")

    @property
    def needs_prose(self):
        return self.kind != "required" or bool(self.substantive_notes)


def filter_conjuncts(predicate):
    """Split only top-level conjunctions. Never change an OR into two requirements."""
    if "and" in predicate.casefold():
        try:
            node = sqlglot.parse_one(predicate, read="presto").unnest()
            if isinstance(node, exp.And):
                return [part.sql(dialect="presto") for part in node.flatten()]
        except (sqlglot.errors.SqlglotError, RecursionError, ValueError):
            pass
    return [predicate]


def _parse_predicate(predicate):
    if predicate:
        try:
            node = sqlglot.parse_one(predicate, read="presto").unnest()
        except (sqlglot.errors.SqlglotError, RecursionError, ValueError):
            return "", "", ()
        negate = isinstance(node, exp.Not)
        if negate:
            node = node.this.unnest()
        if isinstance(node.this, exp.Column):
            name = node.this.sql(dialect="presto")
            if isinstance(node, exp.Is) and isinstance(node.expression, exp.Null):
                return name, "IS NOT NULL" if negate else "IS NULL", ()
            if isinstance(node, exp.In) or not negate:
                if isinstance(node, exp.In) and node.expressions:
                    parts, op = node.expressions, "NOT IN" if negate else "IN"
                elif type(node) in _OPS:
                    parts, op = [node.expression], _OPS[type(node)]
                else:
                    return "", "", ()
                if (
                    type(node) in _OPS
                    and isinstance(node.expression, exp.StrToTime)
                    and all(
                        isinstance(arg, exp.Literal) for arg in node.expression.iter_expressions()
                    )
                ):
                    return name, op, (node.expression.this.sql(dialect="presto"),)
                if all(
                    isinstance(p, (exp.Literal, exp.Boolean))
                    or (isinstance(p, exp.Neg) and isinstance(p.this, exp.Literal))
                    for p in parts
                ):
                    values = tuple(p.sql(dialect="presto") for p in parts)
                    return name, op, values
    return "", "", ()


def make_filter_fact(predicate="", *, kind: FilterKind = "note_only", notes=(), spans=()):
    notes = tuple(n.strip() for n in notes if n.strip() not in {"", "—", "-", "说明", "备注"})
    labels = [unicodedata.normalize("NFKC", n) for n in notes]
    substantive = tuple(
        n
        for n, label in zip(notes, labels, strict=True)
        if not _ROLE.fullmatch(label) and not _DEFAULT_SCOPE_LABEL.fullmatch(label)
    )
    kind = filter_role(labels, kind)
    missing = None
    if not predicate and notes and not substantive:
        missing = f"原文标注了「{'；'.join(notes)}」，但未找到对应的筛选对象和取值"
    name, operator, values = _parse_predicate(predicate)
    placeholder = bool(re.search(r"<[\w.-]+>|\$\{[^}]+\}", predicate))
    if placeholder and kind != "example":
        missing = "筛选值仍为占位符，须核实实际取值"
    # Preserve case and whitespace inside SQL string literals.
    identity = (
        name.casefold() or predicate or missing,
        operator,
        sorted(values),
        kind,
        substantive,
    )
    return FilterFact(
        fact_id=digest(*identity),
        predicate=predicate,
        field_name=name,
        operator=operator,
        values=values,
        kind=kind,
        notes=notes,
        substantive_notes=substantive,
        is_placeholder=placeholder,
        missing_condition_label=missing,
        spans=tuple(spans),
    )


def merge_filter_facts(facts: Iterable[FilterFact]) -> list[FilterFact]:
    merged = {}
    for fact in facts:
        prior = merged.get(fact.fact_id)
        if prior:
            spans = {tuple(s.model_dump().values()): s for s in (*prior.spans, *fact.spans)}
            fact = prior.model_copy(
                update=dict(
                    spans=tuple(spans.values()),
                    notes=tuple(dict.fromkeys((*prior.notes, *fact.notes))),
                )
            )
        merged[fact.fact_id] = fact
    return list(merged.values())


def project_fact(fact, restricted):
    field = fact.field_name.split(".")[-1].strip('"`')
    if field.casefold() in {s.casefold() for s in restricted} or validate_public_content(field):
        field = "该字段"
    return fact.model_copy(update={"public_field": field})


def _value(raw):
    return "「" + raw[1:-1].replace("''", "'") + "」" if raw.startswith("'") else raw


def public_filter_text(fact):
    """Never fall back to a raw expression when its meaning cannot be rendered."""
    if fact.missing_condition_label or fact.kind == "default_unconfirmed":
        return ""
    field = fact.public_field or fact.field_name.split(".")[-1]
    value = "、".join(map(_value, fact.values))
    if fact.kind == "note_only":
        body = "适用条件为" + "；".join(fact.substantive_notes)
    else:
        if not field or not fact.operator:
            return ""
        comparison = {
            ">": f"严格大于 {value}（不包含等于 {value}）",
            "<": f"严格小于 {value}（不包含等于 {value}）",
            ">=": f"大于等于 {value}",
            "<=": f"小于等于 {value}",
            "=": f"等于{value}",
            "!=": f"不等于{value}",
            "NOT IN": f"不属于以下任一取值（{value}）",
            "IN": f"属于以下取值之一（{value}）",
            "IS NULL": "为空",
            "IS NOT NULL": "不为空",
        }[fact.operator]
        if fact.is_placeholder:
            comparison = comparison.replace(value, "示例值").replace(" 示例值", "示例值")
        body = field + comparison
        body += {
            "exploratory": "，为可选业务筛选（不固定）",
            "example": "，仅作示例说明，不作为固定筛选值",
            "required": "，为必选条件",
            "default_adjustable": "，为可调整的默认筛选",
            "default_freq": "，原文标注为默认固定筛选，如特定场景允许取消须另行确认",
        }[fact.kind]
        notes = (
            fact.notes
            if fact.kind in ("default_freq", "default_adjustable")
            else fact.substantive_notes
        )
        if notes:
            body += "。" + "；".join(notes)
    if (
        validate_public_content(body)
        or any(unsafe_public_text(n) for n in fact.notes)
        or any(
            unsafe_public_text(v[1:-1])
            for v in fact.values
            if v.startswith("'") and not fact.is_placeholder
        )
        or re.search(r"[\r\n]|<[a-zA-Z]", body)
    ):
        return ""
    return body.rstrip("。") + "。"


def _paragraph_sources(topics, bindings):
    """Index exact delivered paragraphs with their verified source coordinates."""
    index = {}
    for ref, topic in topics.items():
        lines = topic["markdown"].splitlines()
        for section in topic["sections"]:
            text = "\n".join(lines[section["start_line"] - 1 : section["end_line"]])
            binding = bindings.get((ref, section["section_anchor"]))
            key = (ref, text)
            if (
                key in index
                or not binding
                or binding.get("needs_rebind")
                or binding["content_sha256"] != section["content_sha256"]
                or section["content_sha256"] != sha(text)
            ):
                index[key] = set()
                continue
            index[key] = {
                tuple(s.get(k) for k in SourceSpan.model_fields)
                for s in binding["source_evidence_refs"]
            }
    return index


def verify_delivered_facts(metric_asset, reachable_topics, expected_facts, *, topic_bindings=()):
    """Match a complete paragraph and its source, never tokens across paragraphs."""
    payload = getattr(metric_asset, "payload", metric_asset) or {}
    data = (
        payload
        if hasattr(metric_asset, "payload")
        else (payload.get("nonportable_extensions") or [{}])[0].get("data", payload)
    )
    pending = "business_formula" in payload
    from .sql_variant_admission import _canonical_filter_list

    required = _canonical_filter_list(data.get("required_filters", ()))
    expected = _canonical_filter_list(
        [f.logical_predicate or f.predicate for f in expected_facts if f.executable]
    )
    refs = {r["ref"] for r in data.get("knowledge_refs", ()) if r.get("purpose") == "explanation"}
    topics = {
        t["ref"]: t
        for item in reachable_topics
        if (t := getattr(item, "payload", item)).get("ref") in refs
    }
    bindings = {}
    for item in topic_bindings:
        binding = item.model_dump() if hasattr(item, "model_dump") else item
        bindings[binding["knowledge_ref"], binding["section_anchor"]] = binding
    paragraphs = _paragraph_sources(topics, bindings)
    lines = (payload.get("description") or payload.get("business_formula") or "").splitlines()
    missing = []
    if required != (() if pending else expected):
        missing.append(
            dict(fact_id="required_filters", reason="必选条件与核实的对象、比较符或取值不一致")
        )
    for fact in expected_facts:
        text = public_filter_text(fact)
        reason = None
        if fact.missing_condition_label:
            reason = fact.missing_condition_label
        elif fact.kind == "default_unconfirmed":
            reason = "筛选是否强制尚未确认"
        elif (
            not fact.executable
            and fact.predicate
            and set(required).intersection(
                _canonical_filter_list([fact.logical_predicate or fact.predicate])
            )
        ):
            reason = "可选或示例条件误入必选筛选"
        elif pending or fact.needs_prose:
            if not text:
                reason = "筛选条件无法安全表述"
            elif not fact.knowledge_ref:
                if text not in lines:
                    reason = "指标说明缺少完整筛选条件"
            elif fact.knowledge_ref not in topics:
                reason = "未引用本指标的筛选专题"
            elif (fact.knowledge_ref, text) not in paragraphs:
                reason = "专题缺少完整筛选段落"
            else:
                origins = paragraphs[fact.knowledge_ref, text]
                if not fact.spans or not all(
                    tuple(s.model_dump().values()) in origins for s in fact.spans
                ):
                    reason = "筛选段落与原文出处不一致"
        if reason:
            location = f"原文第 {fact.spans[0].start_line} 行，" if fact.spans else ""
            missing.append(dict(fact_id=fact.fact_id, reason=location + reason))
    return {"ok": not missing, "missing": missing}
