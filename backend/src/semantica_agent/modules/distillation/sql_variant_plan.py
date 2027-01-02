"""Extract physical declarations and prepare native SQL variant candidates in memory."""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from functools import lru_cache
from typing import TYPE_CHECKING

import sqlglot
from sqlglot import exp

from semantica_agent.modules.documents.statements import (
    _EXPLORATORY_FILTER_HEADERS,
    _normalize_exploratory_cell,
    exploratory_filter_table_row,
)
from semantica_agent.modules.semantics.topics import parse_topic
from semantica_agent.semantic_audit.contracts import PhysicalEvidenceItem
from semantica_agent.semantic_audit.grounding import validate_public_content
from semantica_agent.semantic_audit.public_text import (
    _DEFAULT_SCOPE_LABEL,
    contains_sql_predicate_or_expression,
    unsafe_public_text,
)
from semantica_agent.semantic_audit.public_text import (
    contains_sql_arithmetic as contains_sql_arithmetic,
)
from semantica_agent.semantic_audit.public_text import (
    contains_sql_qualified_ref as contains_sql_qualified_ref,
)

from .evidence_identity import (
    Rule,
    equivalent_formula_surfaces,
    overlaps,
    semantic_fingerprint,
    verified_aggregate_expression,
)
from .feedback import digest
from .field_label_evidence import FieldLabelEvidence, _original, has_explicit_mapping
from .filter_facts import (
    FilterKind,
    conflicting_filter_labels,
    filter_conjuncts,
    filter_role,
    is_filter_role_label,
    make_filter_fact,
    merge_filter_facts,
    public_filter_text,
)
from .formula_syntax import looks_like_aggregate, split_top_level_assignment
from .sql_variant_admission import (
    SqlVariantEvidence,
    _canonical_filter_list,
    is_sql_metric_expression,
)
from .topic_evidence import SourceSpan

if TYPE_CHECKING:
    from .native_plan import Claim
    from .verified_variant_evidence import VerifiedContribution

_IDENTIFIER = r"[A-Za-z_][A-Za-z0-9_]*"
_BULLET = re.compile(r"^(?:[-*+][ \t]+|\d+[.)][ \t]+)")
_AGG_METHOD = r"(?:SUM|AVG|MIN|MAX|COUNT)"
# Reserve even malformed declarations for the owner check so they cannot be
# attached as generic field labels. Admission still requires a full match.
_ABBREVIATED_AGGREGATE = re.compile(
    rf"{_AGG_METHOD}\s*\(\s*(?:\.\.\.|…)\s*\)|聚合[ \t]*[:：][ \t]*`?{_AGG_METHOD}[ \t]*\(",
    re.I | re.ASCII,
)
_CAPTION_SCOPES = frozenset({"计算表达式", "公式", "formula", "calculation"})
_STRUCTURAL_TITLE = re.compile(
    r"计算表达式|公式|WHERE[ \t]*过滤条件|涉及字段|涉及表|聚合方式|时间语义|"
    r"维度可拆解性|维度|字段|来源|元数据|物理粒度|粒度|"
    r"Formula|Calculation|WHERE[ \t]+Conditions|Fields|Tables|Aggregation|"
    r"Time[ \t]+Semantics|Dimensions|Grouping|Metadata|Source|Grain|Summary",
    re.I | re.ASCII,
)
_SHORTHAND_HEADING = re.compile(r"#{1,6}[ \t]+\S[^\r\n]*\n(?:[ \t]*\n)*")
_SHORTHAND_ARGUMENT = rf"(?P<argument>\.\.\.|…|{_IDENTIFIER})"
_SHORTHAND = re.compile(
    rf"(?:- 类型[:：][ \t]*`(?P<kind>{_AGG_METHOD})`\n)?"
    rf"- 聚合[:：][ \t]*`(?P<method>{_AGG_METHOD})\({_SHORTHAND_ARGUMENT}\)`",
    re.ASCII | re.I,
)
_METHOD_ONLY = re.compile(
    rf"(?:[-*][ \t]+)?类型[:：][ \t]*(?P<t>`?)(?P<method>{_AGG_METHOD})(?P=t)",
    re.ASCII | re.I,
)
_SHORTHAND_PRESENTATION = re.compile(
    rf"(?:(?:[-*][ \t]+)?类型[:：][ \t]*(?P<t>`?)(?P<kind>{_AGG_METHOD})(?P=t)"
    r"(?:[ \t]*[;；,，][ \t]*|[ \t\r\n]+))?"
    rf"(?:[-*][ \t]+)?聚合[:：][ \t]*(?P<a>`?)(?P<method>{_AGG_METHOD})"
    rf"\({_SHORTHAND_ARGUMENT}\)(?P=a)",
    re.ASCII | re.I,
)
_CONTEXT = (
    "target",
    "business_domain",
    "object",
    "applicable_scope",
    "effective_from",
    "effective_to",
)
_MEASUREMENTS = ("unit", "precision", "grain")
_EXAMPLE_NOTE = re.compile(
    r"(?:值?仅为?示例|示例|(?:时间|日期)?(?:筛选|过滤|条件)?\((?:值?仅为?示例|示例)\))"
)
_EXPLORATORY_NOTE = re.compile(r"(?:业务筛选\(不固定\)|\(不固定\)|不固定)")
_PREDICATES = {_normalize_exploratory_cell(key) for key, _ in _EXPLORATORY_FILTER_HEADERS} | {
    "过滤条件",
    "谓词",
    "predicate",
    "where",
    "where条件",
}
_NOTES = {_normalize_exploratory_cell(value) for _, value in _EXPLORATORY_FILTER_HEADERS} | {
    "备注",
    "描述",
}
_SCOPE_VERB = (
    r"(?:统计|计入|包含|包括|纳入|计算|保留|含|参与|归入|算入|列入|针对|适用|限(?!文字说明))"
)
_EXCLUSION_CUE = re.compile(
    r"排除|除外|剔除|不计入|不纳入|不算|不含|不包括|不包含|去除|去掉|过滤掉|忽略|"
    r"禁止|禁用|不得|不要|勿|\b(?:except|exclud\w*|without|never|not|omit\w*|drop\w*|ignore\w*)\b",
    re.I | re.ASCII,
)
_MANDATORY_NOTE_HINT = re.compile(
    rf"(?:必须执行|必需执行|必须|必需|必选|必填|强制|默认筛选|默认范围|固定筛选|固定条件|"
    rf"(?:不得|不能|不可|不应|不允许|不予|不会|不再|不要|不必|不宜|不准|不许|绝不|决不|不|未|勿|"
    rf"禁止|严禁|剔除|排除|过滤掉?|筛除|除去|去掉|删去|删除|摒除){_SCOPE_VERB}|"
    rf"(?:仅|只|仅仅|只能|只限|仅限(?!文字说明)|必须|必需|务必|强制){_SCOPE_VERB}|"
    rf"不得|不能|不可|不应|不允许|禁止|严禁|剔除|排除|过滤掉|筛除|仅限(?!文字说明))"
)
_FILTER_ROLE_CLAUSE = re.compile(
    r"^(?:(?:并非|不是|非)?(?:时间|日期)?(?:筛选|过滤|条件)?(?:值?仅为?|仅为?)?示例|"
    r"必须执行|必需执行|必须|必需|必选|必填|强制(?:执行)?|仅限|默认筛选|默认范围|"
    r"默认范围\(见示例说明\)|固定筛选|固定条件|业务筛选\(不固定\)|时间筛选\(值仅示例\)|"
    r"(?:时间|日期)?(?:筛选|过滤|条件)?\((?:值?仅为?示例|示例)\)|"
    r"\(不固定\)|不固定|参考|展示说明|补充说明|说明|备注|[A-Za-z0-9]+类|"
    r"按业务范围汇总|仅限文字说明|"
    r"—|-|无|暂无|\(无\)|（无）|不适用)$"
)


def is_substantive_note_condition(note: str, *, standalone=False) -> bool:
    """Fail-closed: any non-role, non-placeholder filter note is a substantive condition."""
    raw = unicodedata.normalize("NFKC", note.strip())
    if not raw or _DEFAULT_SCOPE_LABEL.fullmatch(raw):
        return False
    if not standalone and is_filter_role_label(raw):
        return False
    if unsafe_public_text(note):
        return True
    cleaned = re.sub(r"\s+", "", raw)
    parts = [part for part in re.split(r"[,，;；、。]+", cleaned) if part]
    if parts and all(_FILTER_ROLE_CLAUSE.fullmatch(part) for part in parts):
        return False
    return True


_FIELDS = {"字段", "字段名", "列名", "物理字段", "field", "column"}
_TABLES = {
    "表",
    "表名",
    "所属表",
    "所属表名",
    "来源表",
    "来源表名",
    "物理表",
    "物理表名",
    "table",
    "table_fqn",
}


def contains_abbreviated_aggregate(text: str) -> bool:
    return _ABBREVIATED_AGGREGATE.search(text) is not None


def _is_aggregate_presentation(text: str) -> bool:
    return contains_abbreviated_aggregate(text) or _presentation_parts(text) is not None


def _shorthand_parts(match: re.Match | None) -> tuple[str, str, str] | None:
    if not match:
        return None
    kind = (match["kind"] or "").upper()
    method = match["method"].upper()
    if kind and kind != method:
        return None
    if argument := match["argument"]:
        if argument.upper() == "DISTINCT":
            return None
    return kind, method, argument


def _presentation_parts(text: str, *, frozen=False) -> tuple[str, str, str] | None:
    heading = _SHORTHAND_HEADING.match(text)
    prefix = heading or re.match(r"([^#\r\n:：]+)(?:[:：][ \t]*|\n)", text)
    body = text
    if prefix:
        title = heading[0].lstrip("#").strip() if heading else prefix[1].strip()
        if _presentation_title(title):
            body = text[prefix.end():]
        elif heading:
            return None
    if declared := _METHOD_ONLY.fullmatch(body):
        method = declared["method"].upper()
        return method, method, ""
    # Keep the original bullet grammar for unlabelled frozen excerpts. A collapsed
    # summary alone cannot replace a source that contained two separate bullets.
    grammar = _SHORTHAND if frozen and (heading or body == text) else _SHORTHAND_PRESENTATION
    parts = _shorthand_parts(grammar.fullmatch(body))
    if heading and parts and not parts[0]:
        return None
    return parts


def _presentation_title(title: str) -> bool:
    return _STRUCTURAL_TITLE.fullmatch(title) is not None


def _verified_shorthand(assertion: str, sources: Iterable[str | None]) -> tuple[str, str] | None:
    parts = _presentation_parts(assertion)
    if not parts:
        return None
    _, method, representative = parts
    argument = representative
    heading = _SHORTHAND_HEADING.match(assertion)
    found = False
    heading_verified = not heading
    argument_verified = not argument
    unspecified = ("", "...", "…")
    for text in sources:
        if not isinstance(text, str) or not (fact := _presentation_parts(text, frozen=True)):
            return None
        if fact[1] != method:
            return None
        if fact[2] not in unspecified:
            if argument not in unspecified and argument != fact[2]:
                return None
            argument = fact[2]
            argument_verified = True
        elif fact[2] == representative:
            argument_verified = True
        if heading and text.startswith(heading[0]):
            heading_verified = True
        found = True
    if not found or not heading_verified or not argument_verified:
        return None
    return method, argument


def _anchored_excerpts(sources, raw_lines) -> list[str | None] | None:
    """Return verified frozen excerpts when sources carry line anchors, else None."""
    anchored = [
        row
        for row in sources
        if isinstance(getattr(row, "anchor", None), dict)
        and row.anchor.get("start_line") is not None
        and row.anchor.get("end_line") is not None
        and getattr(row, "fingerprint", None)
    ]
    if not anchored and not any(hasattr(row, "fingerprint") for row in sources):
        return None
    if len(anchored) != len(sources):
        return [None]
    return [_original(row, raw_lines) for row in anchored]


def is_aggregate_shorthand_surface(rule: Rule) -> bool:
    """Return whether a definition rule matches the aggregate-shorthand presentation grammar."""
    if (
        rule.statement_type != "definition"
        or rule.formula is not None
        or rule.object != rule.target
        or rule.conditions
        or rule.exceptions
        or rule.effective_from is not None
        or rule.effective_to is not None
    ):
        return False
    return _presentation_parts(rule.assertion) is not None


def aggregate_shorthand(
    rule: Rule,
    source_texts: Iterable[str | None] | None = None,
    *,
    require_sources: bool = False,
) -> str | None:
    if not is_aggregate_shorthand_surface(rule):
        return None
    if source_texts is None:
        if require_sources:
            return None
        parts = _shorthand_parts(_SHORTHAND.fullmatch(rule.assertion))
        return parts[1] if parts and parts[2] in ("...", "…") else None
    if isinstance(source_texts, str):
        source_texts = (source_texts,)
    fact = _verified_shorthand(rule.assertion, source_texts)
    return fact[0] if fact else None


def _document(claim: Claim):
    origins = {
        tuple(row.anchor.get(k) for k in ("project_id", "doc_id", "version_id"))
        for row in claim.sources
    }
    if len(origins) == 1:
        origin = origins.pop()
        if all(origin):
            return origin
    return None


def _equivalent_formula_groups(claims: list[Claim]) -> list[list[Claim]]:
    groups = []
    by_document = defaultdict(list)
    for claim in claims:
        origin = _document(claim)
        rule = claim.statement
        peers = (
            by_document[origin, rule.target, split_top_level_assignment(rule.formula or "")[1]]
            if origin
            else []
        )
        for group in peers:
            if equivalent_formula_surfaces(group[0].statement, rule):
                group.append(claim)
                break
        else:
            group = [claim]
            groups.append(group)
            peers.append(group)
    for group in groups:
        group.sort(
            key=lambda c: (
                split_top_level_assignment(c.statement.assertion.strip("`"))[0]
                != c.statement.target,
                c.statement.assertion,
            )
        )
    return groups


def _unsettled(claim):
    # Legacy in-memory claims have no ledger status.
    return any(
        getattr(source, "status", None) not in (None, "MERGED")
        or any(
            link.get("status", "MERGED") != "MERGED"
            and link.get("fingerprint") == semantic_fingerprint(claim.statement)
            for link in getattr(source, "rules", ()) or ()
        )
        for source in claim.sources
    )


def structural_scope_matches(scope: str, h1_title: str, target: str) -> bool:
    """Compare whole normalized titles, allowing only exact target qualification."""
    scope, title, target = (" ".join(value.split()) for value in (scope, h1_title, target))
    if not scope or not title or not target:
        return False
    if scope == title:
        for separator in re.finditer(r"[:：] ?| - |[（(] ?", title):
            suffix = title[separator.end():]
            if separator[0].strip() in ("（", "("):
                suffix = suffix.removesuffix("）").removesuffix(")").strip()
            if suffix and suffix != target:
                return False
        return True
    if (
        scope in ("全部", "不适用")
        or _DEFAULT_SCOPE_LABEL.fullmatch(scope)
    ):
        return False
    return title in {
        f"{scope}：{target}", f"{scope}： {target}", f"{scope}:{target}", f"{scope}: {target}",
        f"{scope} - {target}", f"{scope}（{target}）", f"{scope}({target})",
    }


def _blocked_line(anchor, number, dropped, excluded):
    from .synthesis_preview import is_span_excluded

    return number in dropped or is_span_excluded(
        (anchor["doc_id"], anchor["version_id"], number, number), excluded
    )


_SCOPE_SEPARATOR = re.compile(r"[；;/]")


def _requires_heading_proof(headings, scope, *, claims=()):
    if any(_SCOPE_SEPARATOR.search(c.statement.applicable_scope) for c in claims):
        return True
    if scope.casefold() in _CAPTION_SCOPES:
        return True
    # Legacy document-wide declarations may have flat H2 sections without an H1,
    # or reside entirely in a document preamble before the first H1.
    if not headings:
        return False
    if scope not in ("全部", "不适用"):
        return True
    h1_lines = [n for n, (level, _) in headings.items() if level == 1]
    if not h1_lines:
        return False
    first_h1 = min(h1_lines)
    if claims and all(
        type(source.anchor.get("end_line")) is int and source.anchor["end_line"] < first_h1
        for claim in claims
        for source in claim.sources
    ):
        return False
    return True


def _blocked_headings(claim, dropped, excluded, headings):
    if not headings or (not dropped and not excluded):
        return False
    for source in claim.sources:
        anchor = source.anchor
        start = anchor.get("start_line")
        if type(start) is not int:
            return True
        depth = 7
        for n in reversed(headings):
            if n <= start and headings[n][0] < depth:
                if _blocked_line(anchor, n, dropped, excluded):
                    return True
                depth = headings[n][0]
    return False


def _blocked_source(claim, dropped, excluded, headings=None):
    if not dropped and not excluded:
        return False
    for source in claim.sources:
        anchor = source.anchor
        start, end = anchor.get("start_line"), anchor.get("end_line")
        if type(start) is not int or type(end) is not int:
            return True
        for n in range(start, end + 1):
            if _blocked_line(anchor, n, dropped, excluded):
                return True
    return _blocked_headings(claim, dropped, excluded, headings)


def _adjacent_formula(raw_lines, heading, start, end, rule):
    # Inspect the prefix inside a wide anchor as well as the gap before it.
    if heading >= start or end > len(raw_lines):
        return False
    lines = (n for n in range(heading + 1, end + 1) if raw_lines[n - 1].strip())
    first = next(lines, None)
    fence = None
    if first and (opening := re.fullmatch(r" {0,3}(`{3,}[^`]*|~{3,}.*)", raw_lines[first - 1])):
        fence = opening[1][0] * len(re.match(r"[`~]+", opening[1])[0])
        first = next(lines, None)
    if not first or first < start:
        return False
    body = list(raw_lines[first - 1 : end])
    while body and not body[-1].strip():
        body.pop()
    if fence and body and re.fullmatch(rf" {{0,3}}{re.escape(fence)}[ \t]*", body[-1]):
        body.pop()
    expression = "\n".join(body).strip()
    if expression.startswith("`") and expression.endswith("`") and expression.count("`") == 2:
        expression = expression[1:-1].strip()
    collapsed = " ".join(expression.split())
    return any(
        value and (expression == value.strip() or collapsed == " ".join(value.split()))
        for value in (rule.formula, verified_aggregate_expression(rule))
    )


def _composite_heading_path(scope: str) -> tuple[str, str] | None:
    parts = _SCOPE_SEPARATOR.split(scope or "")
    if len(parts) != 2:
        return None
    outer, leaf = (part.strip() for part in parts)
    if outer and _presentation_title(leaf):
        return outer, leaf
    return None


def _presentation_peer(
    peer,
    formulas,
    raw_lines,
    headings,
    *,
    aliases=(),
    dropped=(),
    excluded=(),
    multiple=False,
):
    """Prove one H1 occurrence and structural ancestry at every frozen span."""
    if not headings or not peer.sources or not formulas:
        return False
    owner = formulas[0].statement
    scope = owner.applicable_scope
    origin = _document(peer)
    if (
        not origin
        or _unsettled(peer)
        or any(
            _document(f) != origin or _unsettled(f) or f.statement.applicable_scope != scope
            for f in formulas
        )
    ):
        return False
    names = {owner.target.casefold(), *aliases}
    if owner.display_label:
        names.add(owner.display_label.casefold())
    if peer.statement.target.casefold() not in names:
        return False
    rule = peer.statement
    path = _composite_heading_path(rule.applicable_scope)
    if _SCOPE_SEPARATOR.search(rule.applicable_scope) and path is None:
        return False
    # A document-wide scope names no title. It still needs one unambiguous H1
    # and the same verified ancestry for every occurrence.
    document_wide = scope in ("全部", "不适用") and (
        rule.applicable_scope == scope or path is not None
    )
    if multiple:
        return False
    qualified_roots = [
        n
        for n, (level, title) in headings.items()
        if level == 1
        and structural_scope_matches(title if document_wide else scope, title, owner.target)
    ]
    if len(qualified_roots) == 1:
        caption = False
        root = qualified_roots[0]
    elif not qualified_roots and scope.casefold() in _CAPTION_SCOPES:
        caption = True
        roots = [n for n, (level, _) in headings.items() if level == 1]
        if len(roots) != 1 or (0, "=") in headings.values():
            return False
        root = roots[0]
        # A caption identifies the formula section, never the document owner.
        # Require the target itself as the title or its whole qualified suffix.
        title = headings[root][1]
        prefix = re.split(r"[:：]| - |[（(]", title, maxsplit=1)[0]
        if title != owner.target and (
            prefix == title or not structural_scope_matches(prefix, title, owner.target)
        ):
            return False
    else:
        return False
    if (caption or path) and (
        len(formulas) != 1
        or rule.target != owner.target
        or getattr(rule, "effective_from", None) != owner.effective_from
        or getattr(rule, "effective_to", None) != owner.effective_to
    ):
        return False
    if path:
        outer = path[0]
        if outer != headings[root][1] or rule.object != owner.object:
            return False
        if outer != owner.target and (
            outer == "口径变体" or not structural_scope_matches("口径变体", outer, owner.target)
        ):
            return False
    formula_coords = set()
    for claim in [*formulas, peer]:
        if _blocked_source(claim, dropped, excluded):
            return False
        for source in claim.sources:
            if not _original(source, raw_lines):
                return False
            anchor = source.anchor
            start, end = anchor["start_line"], anchor["end_line"]
            if (caption or path) and claim is not peer:
                formula_coords.add((anchor["doc_id"], anchor["version_id"], start, end))
                if len(formula_coords) != 1:
                    return False
            # Walking backwards, only a shallower heading can enclose the current one.
            depth = 7
            child_scope = False
            for n in reversed(headings):
                if n > end:
                    continue
                level, title = headings[n]
                if n > start:
                    if caption or claim is peer or level < 2 or not _presentation_title(title):
                        return False
                    continue
                if caption and claim is not peer and depth == 7:
                    if (level, title) != (2, scope) or not _adjacent_formula(
                        raw_lines, n, start, end, owner
                    ):
                        return False
                if level >= depth:
                    continue
                if _blocked_line(source.anchor, n, dropped, excluded):
                    return False
                if level == 1:
                    if root != n:
                        return False
                    if claim is peer and path and not child_scope:
                        return False
                    if (
                        claim is peer
                        and not (document_wide or child_scope)
                        and not structural_scope_matches(
                            peer.statement.applicable_scope, title, owner.target
                        )
                    ):
                        return False
                    break
                if level < 2 or not _presentation_title(title):
                    return False
                if depth == 7:
                    child_scope = (
                        (level, title) == (2, path[1]) if path else title == rule.applicable_scope
                    )
                depth = level
            else:
                return False
    return True


def _matches_aggregate_context(
    metadata: Rule, formula: Rule, method: str, *, heading_scope=False
) -> bool:
    if not method or any(
        getattr(metadata, k) != getattr(formula, k)
        for k in _CONTEXT if not (heading_scope and k == "applicable_scope")
    ):
        return False
    if any(getattr(metadata, k) not in ("不适用", getattr(formula, k)) for k in _MEASUREMENTS):
        return False
    rhs = verified_aggregate_expression(formula)
    return bool(rhs and _aggregate_method(rhs) == method)


def _matches_aggregate_shorthand(
    metadata: Rule, formula: Rule, *, method: str | None = None, heading_scope=False,
    source_argument="",
) -> bool:
    method = method or aggregate_shorthand(metadata)
    if not method or not _matches_aggregate_context(
        metadata, formula, method, heading_scope=heading_scope
    ):
        return False
    parts = _presentation_parts(metadata.assertion)
    if not parts or parts[1] != method:
        return False
    argument = source_argument or parts[2]
    if argument in ("", "...", "…"):
        return True
    rhs = verified_aggregate_expression(formula)
    if not rhs:
        return False
    aggregate = sqlglot.parse_one(rhs, read="doris")
    return not aggregate.expressions and aggregate.this == exp.column(argument)


@lru_cache(maxsize=512)
def _aggregate_method(rhs: str) -> str | None:
    root = sqlglot.parse_one(rhs, read="doris")
    if not isinstance(root, exp.AggFunc) or root.find(exp.Distinct) is not None:
        return None
    return root.sql_name()


def verified_aggregate_group(claim: Claim, raw_lines) -> tuple[str, str] | None:
    """Prove the reduced presentation without losing a concrete source operand."""
    if (
        not is_aggregate_shorthand_surface(claim.statement)
        or not _document(claim)
        or _unsettled(claim)
    ):
        return None
    excerpts = _anchored_excerpts(claim.sources, raw_lines)
    if excerpts is None:
        # Legacy in-memory claims have no frozen excerpts and retain the strict grammar.
        method = aggregate_shorthand(claim.statement)
        return (method, "") if method else None
    key = semantic_fingerprint(claim.statement)
    for source in claim.sources:
        links = getattr(source, "rules", None) or ()
        if (links or getattr(source, "status", None) is not None) and not any(
            link.get("fingerprint") == key for link in links
        ):
            return None
    return _verified_shorthand(claim.statement.assertion, excerpts)


def _aggregate_metadata_owner(
    claim: Claim, groups: list[list[Claim]], *, method: str | None = None, raw_lines, headings=None,
    dropped=(), excluded=(),
) -> list[Claim] | None:
    fact = verified_aggregate_group(claim, raw_lines)
    if not fact or (method is not None and method != fact[0]):
        return None
    method, source_argument = fact
    origin = _document(claim)
    if headings is None:
        headings = {}
        _sections("\n".join(raw_lines), headings=headings)
    owner_scope = (
        groups[0][0].statement.applicable_scope
        if len(groups) == 1
        else claim.statement.applicable_scope
    )
    effective_scope = (
        owner_scope
        if claim.statement.applicable_scope in ("全部", "不适用")
        else claim.statement.applicable_scope
    )
    heading_scope = _requires_heading_proof(
        headings, effective_scope, claims=[claim, *(groups[0] if len(groups) == 1 else ())]
    )
    if heading_scope and not _presentation_peer(
        claim, groups[0] if groups else [], raw_lines, headings, dropped=dropped,
        excluded=excluded, multiple=len(groups) > 1,
    ):
        return None
    matches = [
        group for group in groups
        if origin == _document(group[0]) and _matches_aggregate_context(
            claim.statement, group[0].statement, method, heading_scope=heading_scope
        )
    ]
    if len(matches) != 1 or not all(
        not _unsettled(member) and _matches_aggregate_shorthand(
            claim.statement, member.statement, method=method, heading_scope=heading_scope,
            source_argument=source_argument,
        ) for member in matches[0]
    ):
        return None
    if not heading_scope and any(
        _blocked_source(member, dropped, excluded, headings) for member in [claim, *matches[0]]
    ):
        return None
    return matches[0]


def _attach_aggregate_metadata(
    claims, formula_groups, candidates, rejected_ids=(), *, text="", headings=None,
    excluded_spans=None, dropped_lines=None,
):
    """Attach shorthand only to one validated, unambiguous, non-rejected formula group."""
    rejected = set(rejected_ids)
    by_owner = {
        id(owner_claim): candidate
        for candidate in candidates
        for owner_claim in (candidate.claim, *candidate.corroborating)
    }
    associated = {
        id(peer)
        for candidate in candidates
        for peer in (*candidate.peers, *candidate.metadata)
    }
    raw_lines = text.splitlines()
    for claim in claims:
        if id(claim) in associated or has_explicit_mapping(claim):
            continue
        excluded = (excluded_spans or {}).get(claim.statement.target.casefold(), ())
        group = _aggregate_metadata_owner(
            claim, formula_groups, raw_lines=raw_lines, headings=headings,
            dropped=dropped_lines or (), excluded=excluded,
        )
        if group is None or any(id(member) in rejected for member in group):
            continue
        matched = {
            id(by_owner[id(member)]): by_owner[id(member)]
            for member in group
            if id(member) in by_owner
        }
        if len(matched) != 1:
            continue
        candidate = next(iter(matched.values()))
        if candidate.ambiguous or claim in candidate.metadata:
            continue
        owner = group[0]
        evidence = candidate.evidence
        if (
            evidence.domain == owner.statement.business_domain
            and evidence.metric_name == owner.statement.target
            and evidence.formula == verified_aggregate_expression(owner.statement)
        ):
            candidate.metadata.append(claim)
            associated.add(id(claim))


def source_pairs(claim):
    return {(row.anchor["doc_id"], row.anchor["version_id"]) for row in claim.sources}


def _normalize_section_title(title: str) -> str:
    cleaned = re.sub(r"(?:^|[ \t])#+$", "", title.strip()).strip()
    cleaned = re.sub(r"[*_`~\\]+", "", cleaned)
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", cleaned)).rstrip(":").upper()


def _leading_indent_cols(text: str, start_col: int = 0) -> int:
    cols = start_col
    for ch in text:
        if ch == " ":
            cols += 1
        elif ch == "\t":
            cols += 4 - (cols % 4)
        else:
            break
    return cols - start_col


def _col_width(text: str, start_col: int = 0) -> int:
    cols = start_col
    for ch in text:
        if ch == "\t":
            cols += 4 - (cols % 4)
        else:
            cols += 1
    return cols - start_col


def _deduct_indent(text: str, max_cols: int, start_col: int = 0) -> tuple[int, str, int]:
    cols = 0
    col = start_col
    idx = 0
    while idx < len(text) and cols < max_cols:
        ch = text[idx]
        if ch == " ":
            cols += 1
            col += 1
            idx += 1
        elif ch == "\t":
            step = 4 - (col % 4)
            idx += 1
            if cols + step > max_cols:
                remainder = (cols + step) - max_cols
                return max_cols, (" " * remainder) + text[idx:], start_col + max_cols
            cols += step
            col += step
        else:
            break
    return cols, text[idx:], col


def _consume_blockquote(text: str, start_col: int) -> tuple[str, int] | None:
    if _leading_indent_cols(text, start_col) >= 4:
        return None
    qmatch = re.match(r"^[ ]{0,3}>", text)
    if not qmatch:
        return None
    col = start_col + _col_width(qmatch.group(0), start_col)
    rest = text[qmatch.end() :]
    if rest.startswith((" ", "\t")):
        _, rest, col = _deduct_indent(rest, 1, col)
    return rest, col


def _walk_container_stack(
    raw: str, stack: list[tuple[str, int]]
) -> tuple[list[tuple[str, int]], str, int]:
    rest = raw
    col = 0
    kept: list[tuple[str, int]] = []
    for kind, width in stack:
        if kind == "quote":
            consumed = _consume_blockquote(rest, col)
            if consumed is not None:
                rest, col = consumed
                kept.append((kind, 0))
                continue
            break
        if not rest.strip():
            kept.append((kind, width))
            continue
        if _leading_indent_cols(rest, col) >= width:
            _, rest, col = _deduct_indent(rest, width, col)
            kept.append((kind, width))
            continue
        break
    return kept, rest, col


_KNOWN_TABLE_HEADERS = _PREDICATES | _NOTES | _FIELDS | _TABLES


def _sections(text, *, headings=None):
    sections: dict[str, list[tuple[int, str]]] = {}
    current = None
    fence = None
    fence_stack: list[tuple[str, int]] = []
    stack: list[tuple[str, int]] = []
    paragraph: list[tuple[int, str]] = []
    paragraph_stack: list[tuple[str, int]] = []
    for number, raw in enumerate(text.splitlines(), 1):
        stack, rest, col = _walk_container_stack(raw, stack)
        if fence:
            if stack[: len(fence_stack)] != fence_stack:
                fence = None
            else:
                fline = rest.strip()
                if (
                    stack == fence_stack
                    and _leading_indent_cols(rest, col) < 4
                    and re.fullmatch(rf"{fence[0]}{{{len(fence)},}}", fline)
                ):
                    fence = None
                    continue
                if current == "WHERE过滤条件" and fline:
                    sections[current].append((number, fline))
                continue
        if not rest.strip():
            paragraph.clear()
            continue
        section_rest = rest
        has_list = False
        while _leading_indent_cols(rest, col) < 4:
            if (consumed := _consume_blockquote(rest, col)) is not None:
                stack.append(("quote", 0))
                rest, col = consumed
                section_rest = rest
                continue
            if lmatch := re.match(r"^([ ]{0,3}(?:[-*+]|\d{1,9}[.)]))([ \t]+|$)", rest):
                has_list = True
                marker_text, pad_text = lmatch.group(1), lmatch.group(2)
                marker_w = _col_width(marker_text, col)
                pad_w = _col_width(pad_text, col + marker_w)
                if not pad_text or pad_w >= 5:
                    width = marker_w + 1
                    _, rest, col = _deduct_indent(rest[len(marker_text) :], 1, col + marker_w)
                else:
                    width = marker_w + pad_w
                    col += width
                    rest = rest[lmatch.end() :]
                stack.append(("list", width))
                continue
            break
        line = section_rest.strip()
        content_line = rest.strip()
        indented = _leading_indent_cols(rest, col) >= 4
        if has_list:
            paragraph.clear()
        if not indented and (opening := re.match(r"^(?:(`{3,})[^`]*|(~{3,}).*)$", content_line)):
            fence = opening[1] or opening[2]
            fence_stack = list(stack)
            paragraph.clear()
            continue
        if paragraph and not has_list and not indented and re.fullmatch(r"=+|-+", content_line):
            candidate = _normalize_section_title(" ".join(item[1] for item in paragraph))
            same_quotes = [k for k, _ in stack if k == "quote"] == [
                k for k, _ in paragraph_stack if k == "quote"
            ]
            valid_setext = same_quotes and (
                stack == paragraph_stack or candidate in _PHYSICAL_SECTIONS
            )
            if valid_setext:
                if (
                    current == "WHERE过滤条件"
                    and candidate not in _PHYSICAL_SECTIONS
                    and any(contains_sql_predicate_or_expression(item[1]) for item in paragraph)
                ):
                    paragraph.clear()
                    sections[current].append((number, line))
                    continue
                if current and current in sections:
                    para_lines = {n for n, _ in paragraph}
                    sections[current] = [
                        item for item in sections[current] if item[0] not in para_lines
                    ]
                current = candidate or None
                if headings is not None:
                    headings[paragraph[0][0]] = (0, "=" if content_line.startswith("=") else "")
                paragraph.clear()
                if current:
                    sections.setdefault(current, [])
                continue
            paragraph.clear()
        if stack != paragraph_stack:
            paragraph.clear()
        if not indented and (heading := re.match(r"^(#{1,6})\s*(.+)", content_line)):
            paragraph.clear()
            current = _normalize_section_title(heading[2]) or None
            if headings is not None:
                atx = re.fullmatch(r" {0,3}(#{1,6})[ \t]+(\S.*)", raw.rstrip())
                headings[number] = (len(atx[1]), atx[2]) if atx else (0, "")
            if current:
                sections.setdefault(current, [])
            continue
        if "|" in content_line or indented or not content_line:
            paragraph.clear()
        else:
            paragraph_stack = list(stack)
            paragraph.append((number, content_line))
        if current and line:
            sections[current].append((number, line))
    return sections


def _unwrap_cell(cell: str) -> str:
    value = cell.strip()
    if len(value) >= 2 and value[0] == value[-1] == "`" and "`" not in value[1:-1]:
        return value[1:-1].strip()
    return value


def _cells(line):
    if "|" not in line:
        return []
    body = line.strip().removeprefix("|").removesuffix("|")
    return [_unwrap_cell(cell) for cell in body.split("|")]


def _separator(cells):
    return cells and all(re.fullmatch(r":?-+:?", cell) for cell in cells)


def _rows(lines, *, strict_headers=None):
    rows = [(number, _cells(line)) for number, line in lines]
    header = []
    previous = 0
    for i, (number, cells) in enumerate(rows):
        if previous + 1 != number or not cells:
            header = []
        previous = number
        if not cells or _separator(cells):
            continue
        if (
            i + 1 < len(rows)
            and rows[i + 1][0] == number + 1
            and _separator(rows[i + 1][1])
            and (
                (
                    any(cells)
                    and all(_normalize_exploratory_cell(c) in strict_headers for c in cells if c)
                )
                if strict_headers is not None
                else not any(
                    _normalize_exploratory_cell(cell) not in _KNOWN_TABLE_HEADERS
                    and contains_sql_predicate_or_expression(cell)
                    for cell in cells
                )
            )
        ):
            header = [_normalize_exploratory_cell(value) for value in cells]
            continue
        yield number, header, cells


def _column(header, cells, names, default):
    index = next((i for i, name in enumerate(header) if name in names), default)
    return cells[index] if index is not None and index < len(cells) else ""


def _tables(sections, expression):
    sources = []
    for _, line in sections.get("涉及表", ()):
        if _BULLET.match(line):
            value = _BULLET.sub("", line).strip().strip("`")
            sources.append(value or "-")
    for _, header, row in _rows(sections.get("涉及字段", ())):
        table = _column(header, row, _TABLES, 1 if not header else None)
        if table not in ("", "—", "-"):
            sources.append(table)
    try:
        tree = sqlglot.parse_one(expression, read="doris")
    except (sqlglot.errors.SqlglotError, RecursionError):
        return sources
    for column in tree.find_all(exp.Column):
        if len(column.parts) >= 3 or (column.table and not sources):
            sources.append(".".join(part.name for part in column.parts[:-1]))
    return sources


def _grain(sections, fallback):
    has_explicit = "物理粒度" in sections or "粒度" in sections
    lines = sections["物理粒度"] if "物理粒度" in sections else sections.get("粒度", [])
    if has_explicit:
        if not lines:
            return [], True
        values = [line for _, line in lines if "|" not in line]
        for _, header, cells in _rows(lines):
            if len(cells) != 1 or len(header) != 1:
                return [], True
            values.append(cells[0])
    else:
        values = [fallback]
    names = []
    for line in values:
        for value in re.split(r"[,，、]", _BULLET.sub("", line.strip())):
            name = value.strip().strip("`")
            if not re.fullmatch(_IDENTIFIER, name):
                return [], has_explicit
            names.append(name)
    return list(dict.fromkeys(names)), False


@dataclass
class VariantRow:
    line: int
    cells: list[str]
    predicate: str = ""
    notes: list[str] = field(default_factory=list)
    dimension: str = ""
    filter_kind: FilterKind = "note_only"
    unrecoverable: bool = False

    @property
    def annotations(self):
        """Keep a filter role and its parenthesized explanation together."""
        values = set(self.notes)
        for note in self.notes:
            if match := re.fullmatch(r"[^()（）]*[(（]([^()（）]+)[)）]", note):
                if is_filter_role_label(match[1]) and filter_role([match[1]]) == "example":
                    values.update((match[1], f"({match[1]})", f"（{match[1]}）"))
                else:
                    values.add(match[1])
        return values

    @property
    def projected_notes(self):
        if self.filter_kind != "example":
            return self.notes
        return set(self.notes) | {
            text for text in self.annotations
            if is_filter_role_label(text.strip("()（）"))
            and filter_role([text.strip("()（）")]) == "example"
        }


def _filter_row(number, header, cells):
    result = VariantRow(number, cells)
    if (
        not cells
        or _separator(cells)
        or (
            not header
            and any(cells)
            and all(_normalize_exploratory_cell(c) in _PREDICATES | _NOTES for c in cells if c)
        )
    ):
        return result
    if header:
        pred_indices = [i for i, h in enumerate(header) if h in _PREDICATES]
        pred_values = [
            cells[i] for i in pred_indices if i < len(cells) and cells[i] not in ("", "—", "-")
        ]
        if (
            len(pred_indices) > 1
            or any(
                h not in _PREDICATES | _NOTES and v not in ("", "—", "-")
                for h, v in zip(header, cells, strict=False)
            )
            or any(v not in ("", "—", "-") for v in cells[len(header) :])
        ):
            result.unrecoverable = True
            return result
        predicate = pred_values[0] if pred_values else ""
        notes = [v for h, v in zip(header, cells, strict=False) if h in _NOTES]
    else:
        if any(v not in ("", "—", "-") for v in cells[2:]):
            result.unrecoverable = True
            return result
        predicate = cells[0]
        notes = cells[1:2]
    result.notes = [note for note in notes if note not in ("", "—", "-")]
    if predicate in ("", "—", "-"):
        if any(
            not _DEFAULT_SCOPE_LABEL.fullmatch(unicodedata.normalize("NFKC", note.strip()))
            and (
                _MANDATORY_NOTE_HINT.search(note)
                or is_substantive_note_condition(note, standalone=True)
            )
            for note in result.notes
        ):
            result.unrecoverable = True
        return result
    result.predicate = predicate
    normalized = [re.sub(r"\s+", "", unicodedata.normalize("NFKC", note)) for note in result.notes]
    approved = (
        exploratory_filter_table_row("|" + "|".join(cells) + "|", "|" + "|".join(header) + "|")
        if len(header) == len(cells) == 2
        else None
    )
    if approved:
        result.filter_kind = {
            "业务筛选(不固定)": "exploratory",
            "时间筛选(值仅示例)": "example",
        }.get(approved[1], "required")
    elif normalized and re.match(r"业务筛选\(不固定\)[，,；;。]", normalized[0]):
        result.filter_kind = "exploratory"
    elif normalized and re.match(r"(?:时间筛选\(值仅示例\)|值仅示例)[，,；;。]", normalized[0]):
        result.filter_kind = "example"
    elif normalized and all(_EXPLORATORY_NOTE.fullmatch(note) for note in normalized):
        result.filter_kind = "exploratory"
    elif normalized and (
        all(_EXAMPLE_NOTE.fullmatch(note) for note in normalized)
        or (
            normalized == ["参考"]
            and re.fullmatch(r"[A-Za-z_]\w*\s*=\s*'<(?:date|time)>'", predicate)
        )
    ):
        result.filter_kind = "example"
    else:
        result.filter_kind = "required"
    result.filter_kind = filter_role(result.notes, result.filter_kind)
    return result


def _dimension_row(number, header, cells):
    name = _column(header, cells, _FIELDS | {"维度", "维度名", "dimension"}, 0)
    enabled = _column(header, cells, {"可拆解", "是否可拆解", "可拆解性", "是否支持", "支持"}, 1)
    method = _column(header, cells, {"方式", "拆解方式", "来源", "依据", "方法", "method"}, 2)
    if (
        name not in ("", "—", "(未检测)")
        and "✅" in enabled
        and "❌" not in enabled
        and method.upper() == "GROUP BY"
    ):
        return VariantRow(number, cells, dimension=name)


_PHYSICAL_SECTIONS = frozenset(
    {"涉及表", "涉及字段", "WHERE过滤条件", "维度可拆解性", "物理粒度", "粒度"}
)


def has_physical_context(text: str) -> bool:
    return bool(_sections(text).keys() & _PHYSICAL_SECTIONS)


def mapping_context_matches(text: str, grain: str) -> bool:
    sections = _sections(text)
    if sections.keys() & {"涉及表", "涉及字段", "WHERE过滤条件", "维度可拆解性"}:
        return False
    if "物理粒度" not in sections and "粒度" not in sections:
        return True
    columns, invalid = _grain(sections, grain)
    return not invalid and columns == [grain]


def _document_rows(sections):
    where_lines = sections.get("WHERE过滤条件", ())
    for row in _rows(where_lines, strict_headers=_PREDICATES | _NOTES):
        yield _filter_row(*row)
    for number, line in where_lines:
        if "|" in line:
            continue
        stripped = re.sub(r"^(?:>[ \t]*)+", "", line)
        cleaned = _unwrap_cell(_BULLET.sub("", stripped))
        if (
            cleaned not in ("", "—", "-", "无", "暂无", "(无)", "（无）")
            and not _DEFAULT_SCOPE_LABEL.fullmatch(unicodedata.normalize("NFKC", cleaned))
            and (
                contains_sql_predicate_or_expression(cleaned)
                or is_substantive_note_condition(cleaned, standalone=True)
            )
        ):
            yield VariantRow(number, [line], unrecoverable=True)
    for row in _rows(sections.get("维度可拆解性", ())):
        if dimension := _dimension_row(*row):
            yield dimension


@dataclass
class VariantCandidate:
    claim: Claim
    evidence: SqlVariantEvidence
    override: bool
    peers: list[Claim] = field(default_factory=list)
    restrictions: list[Claim] = field(default_factory=list)
    # Independently routed mappings still constrain execution.
    external_restrictions: list[Claim] = field(default_factory=list)
    temporal_dependencies: set[str] = field(default_factory=set)
    metadata: list[Claim] = field(default_factory=list)
    corroborating: list[Claim] = field(default_factory=list)
    ambiguous: bool = False
    explicit_grain_invalid: bool = False
    grain_conflict: bool = False
    unresolved_exclusions: list[str] = field(default_factory=list)
    period_conflict: bool = False
    composed_sources: bool = False
    filter_mismatch: bool = False
    unrecoverable_filter: bool = False

    rows: list[tuple[VariantRow, list[SourceSpan], Claim | None]] = field(default_factory=list)

    contributions: tuple[VerifiedContribution, ...] = ()
    field_labels: tuple[FieldLabelEvidence, ...] = ()

    @property
    def filter_facts(self):
        facts = self.evidence.filter_facts.copy()
        represented = {f.predicate for f in facts}
        for predicate in self.evidence.filter_predicates:
            if predicate not in represented:
                facts.append(make_filter_fact(predicate, kind="required"))
        return merge_filter_facts(
            fact
            if part == fact.predicate
            else make_filter_fact(part, kind=fact.kind, notes=fact.notes, spans=fact.spans)
            for fact in facts
            for part in (filter_conjuncts(fact.predicate) if fact.executable else [fact.predicate])
        )

    @property
    def claims(self) -> list[Claim]:
        return [self.claim, *self.peers, *self.corroborating, *self.metadata, *self.restrictions]

    def has_unsettled_evidence(self):
        return any(_unsettled(c) for c in (*self.claims, *self.external_restrictions))

    def has_conflicting_filter_roles(self):
        roles = {}
        for fact in self.evidence.filter_facts:
            if not fact.predicate:
                continue
            if conflicting_filter_labels(fact.notes):
                return True
            role = "required" if fact.executable else fact.kind
            for key in _canonical_filter_list([fact.predicate]):
                if roles.setdefault(key, role) != role:
                    return True
        return False

    def add_row(self, row, spans, peer=None):
        self.rows.append((row, spans, peer))
        evidence = self.evidence
        if row.predicate or row.notes:
            fact = make_filter_fact(
                row.predicate, kind=row.filter_kind, notes=row.notes, spans=spans
            )
            if fact.predicate or fact.notes:
                evidence.filter_facts.append(fact)
        if row.unrecoverable:
            self.unrecoverable_filter = True
            return
        if row.filter_kind == "example":
            return
        if not self.override:
            if (
                row.predicate
                and row.filter_kind in ("required", "default_freq")
                and row.predicate not in evidence.required_filters
            ):
                evidence.required_filters.append(row.predicate)
                evidence.filter_predicates.append(row.predicate)
            if row.dimension and row.dimension not in evidence.dimension_columns:
                evidence.dimension_columns.append(row.dimension)
            for note in row.notes:
                if note not in evidence.explanatory_notes:
                    evidence.explanatory_notes.append(note)


def _candidate(claim, sections, overrides):
    rule = claim.statement
    if override := overrides.get(rule.target.casefold()):
        return VariantCandidate(
            claim, SqlVariantEvidence.model_validate(override).model_copy(deep=True), True
        )
    if not rule.formula:
        return None
    _, expression = split_top_level_assignment(rule.formula)
    # Keep malformed aggregate attempts on the physical syntax rejection path.
    if not (is_sql_metric_expression(expression) or looks_like_aggregate(expression)):
        return None
    sources = _tables(sections, expression)
    grain_columns, explicit_grain_invalid = _grain(sections, rule.grain)
    evidence = SqlVariantEvidence(
        domain=rule.business_domain,
        metric_name=rule.target,
        formula=expression,
        source_tables=sources,
        grain_columns=grain_columns,
    )
    return VariantCandidate(claim, evidence, False, explicit_grain_invalid=explicit_grain_invalid)


def _sibling_row(peer, rows, index):
    rule = peer.statement
    dimension = rule.statement_type != "filter"
    text = rule.assertion.strip()
    cells = _cells(text)
    if not dimension and not (cells or contains_sql_predicate_or_expression(text)):
        return None
    value = text.strip("`")
    anchors = {s.start_line for s in peer.spans() if s.start_line == s.end_line}
    # Prefer any single-line anchor, then document order among equivalent rows.
    for lines in (anchors, (None,)):
        positions = (
            index[dimension, line, key]
            for line in lines
            for key in (tuple(cells), value)
            if (dimension, line, key) in index
        )
        if (match := min(positions, default=None)) is not None:
            return rows[match]
    return _dimension_row(0, [], cells) if dimension else _filter_row(0, [], cells or [value])


def variant_siblings(claims, candidates, targets, rows):
    peers = [
        c for c in claims if c.statement.statement_type in ("filter", "definition", "boundary")
    ]
    if not peers:
        return
    by_target = defaultdict(list)
    for candidate in candidates:
        by_target[candidate.claim.statement.target.casefold()].append(candidate)
    index = {}
    for position, row in enumerate(rows):
        dimension, cells = bool(row.dimension), tuple(row.cells)
        for key in (cells, row.predicate, *row.notes):
            index.setdefault((dimension, row.line, key), position)
        # Without an anchor a note cannot own a row, nor can a bare example predicate.
        index.setdefault((dimension, None, cells), position)
        if row.filter_kind in ("required", "default_freq", "note_only"):
            index.setdefault((dimension, None, row.predicate), position)
    for peer in peers:
        if has_explicit_mapping(peer):
            continue
        if not (row := _sibling_row(peer, rows, index)):
            continue
        rule = peer.statement
        named = {rule.target.casefold(), rule.object.casefold()} & targets
        if len(named) > 1:
            owners = candidates if len(candidates) > 1 else []
        else:
            owners = list(by_target[named.pop()] if named else candidates)
        norm_scope = " ".join(rule.applicable_scope.split())
        owners = [
            c
            for c in owners
            if c.claim.statement.business_domain == rule.business_domain
            and " ".join(c.claim.statement.applicable_scope.split()) == norm_scope
            and overlaps(
                rule.effective_from,
                rule.effective_to,
                c.claim.statement.effective_from,
                c.claim.statement.effective_to,
            )
        ]
        yield peer, row, owners


def structured_sources(claim):
    """Keep empty receipts distinct from legacy claims and preserve the issuing source."""
    key = None
    sources = []
    for row in claim.sources:
        for link in getattr(row, "rules", ()):
            if "physical_evidence" not in link:
                continue
            if key is None:
                key = semantic_fingerprint(claim.statement)
            if link.get("fingerprint") == key:
                values = [PhysicalEvidenceItem.model_validate(v) for v in link["physical_evidence"]]
                sources.append((row, values))
    return sources or None


def structured_evidence(claim):
    sources = structured_sources(claim)
    return None if sources is None else [item for _, items in sources for item in items]


def public_field_names(text):
    """Use only explicit, unambiguous field labels from the frozen document."""
    names = defaultdict(set)
    for _, header, cells in _rows(_sections(text).get("涉及字段", ())):
        if header == ["字段", "业务名称"] and len(cells) == 2:
            names[cells[0].casefold()].add(cells[1])
    return {field: next(iter(labels)) for field, labels in names.items() if len(labels) == 1}


def _apply_structured_filters(candidates, filters, lines, by_owner, covered, conflicts=()):
    """Check formula receipts against rows assigned by the document ownership pass."""
    conflict_lines = set(conflicts)
    table_predicates = {key for rows in by_owner.values() for key in rows}
    for candidate in candidates:
        filter_rows = by_owner[id(candidate)]
        represented = set()
        for f, coordinates in filters[id(candidate)]:
            note = f.kind == "EXPLANATORY"
            source = f.source_span.strip()
            cells = _cells(source) or [source]
            notes = (
                [cell for cell in cells if cell != f.expression] if f.expression in cells else []
            )
            origins = [lines[n] for n in coordinates if n in lines]
            if lines and any(
                n not in lines or lines[n].start_line != n or lines[n].end_line != n
                or (lines[n].doc_id, lines[n].version_id) not in source_pairs(candidate.claim)
                for n in coordinates
            ):
                candidate.filter_mismatch = True
                continue
            key = _canonical_filter_list([f.expression]) if not note else ()
            matches = [r for r in filter_rows.get(key, ()) if r.line in coordinates]
            kind = "note_only" if note else f.kind.lower()
            if matches:
                represented.update(r.line for r in matches)
                labels = {
                    tuple(" ".join(unicodedata.normalize("NFKC", n).split()) for n in r.notes)
                    for r in matches
                }
                match = matches[0]
                if (
                    len(labels) != 1
                    or any(
                        (r.filter_kind in ("required", "default_freq")) != (kind == "required")
                        or (r.filter_kind == "example") != (kind == "example")
                        for r in matches
                    )
                    or (
                        source != f.expression
                        and cells != match.cells
                        and not any(
                            source in (f"L{r.line}", f"L{r.line}-L{r.line}") for r in matches
                        )
                    )
                ):
                    candidate.filter_mismatch = True
                    continue
                cells, notes, kind = match.cells, match.notes, match.filter_kind
                origins = [lines[r.line] for r in matches if r.line in lines]
                if len(matches) > 1 and not lines:
                    candidate.filter_mismatch = True
                    continue
            elif key in table_predicates and not conflict_lines.intersection(coordinates):
                candidate.filter_mismatch = True
                continue
            row = VariantRow(
                0,
                cells,
                predicate="" if note else f.expression,
                notes=[f.expression] if note else notes,
                filter_kind=filter_role(notes, kind),
            )
            candidate.add_row(row, origins)
        if any(
            row.line not in covered and row.line not in represented
            for occurrences in filter_rows.values()
            for row in occurrences
        ):
            candidate.filter_mismatch = True


def document_variants(
    claims,
    text,
    lines,
    overrides,
    *,
    all_targets=None,
    frozen_formula_targets=(),
    owner_aliases=None,
    rejected=None,
    excluded_spans=None,
    dropped_lines=None,
    restricted_identifiers=(),
):
    formulas = [c for c in claims if c.statement.statement_type == "formula"]
    if not formulas:
        return [], []
    # An explicit empty evidence list still opts out of legacy Markdown inference.
    evidence = {id(c): structured_sources(c) for c in formulas}
    structured = []
    ambiguous_peers = []
    mixed = any(items is not None for items in evidence.values())
    formula_groups = _equivalent_formula_groups(formulas)
    local_rejected = []
    if mixed:
        from .verified_variant_evidence import compose_structured_variants

        structured_claims = [
            c
            for c in claims
            if not (
                c.statement.statement_type == "definition"
                and _is_aggregate_presentation(c.statement.assertion)
            )
        ]
        structured, ambiguous_peers = compose_structured_variants(
            structured_claims, evidence, text, lines, all_targets, excluded_spans, dropped_lines,
            frozen_formula_targets, owner_aliases or {}, local_rejected, restricted_identifiers,
        )
        if rejected is not None:
            rejected.extend(local_rejected)
        associated = {id(peer) for c in structured for peer in c.peers}
        associated.update(id(peer) for peer in ambiguous_peers)
        remaining_claims = [
            c
            for c in claims
            if id(c) not in associated
            and (evidence[id(c)] if id(c) in evidence else structured_evidence(c)) is None
        ]
        legacy_formulas = [c for c in remaining_claims if c.statement.statement_type == "formula"]
    else:
        remaining_claims = list(claims)
        legacy_formulas = formulas
    rejected_ids = {id(c) for c in local_rejected}
    headings = {}
    sections = _sections(text, headings=headings)
    active = {c.statement.target.casefold() for c in formulas}
    if headings and any(t.casefold() not in active for t in frozen_formula_targets):
        formula_groups = []
    targets = {c.statement.target.casefold() for c in legacy_formulas} | set(all_targets or ())
    legacy_groups = _equivalent_formula_groups(legacy_formulas)
    candidates = []
    for primary, *others in legacy_groups:
        if candidate := _candidate(primary, sections, overrides):
            candidate.corroborating = others
            candidates.append(candidate)
    if not candidates:
        _attach_aggregate_metadata(
            claims, formula_groups, structured, rejected_ids, text=text, headings=headings,
            excluded_spans=excluded_spans, dropped_lines=dropped_lines,
        )
        return structured, ambiguous_peers
    if mixed:
        # Legacy inference has document-wide scope and cannot establish separate
        # ownership of physical sections shared with structured formulas.
        if has_physical_context(text) or ambiguous_peers or any(
            c.peers or c.evidence.source_tables or c.evidence.grain_columns
            or c.evidence.dimension_columns or c.filter_mismatch for c in structured
        ):
            for candidate in [*structured, *candidates]:
                candidate.ambiguous = True
            for candidate in candidates:
                candidate.evidence.source_tables = []
                candidate.evidence.source_table = ""
                candidate.evidence.grain_columns = []
            return [*structured, *candidates], ambiguous_peers
    rows = list(_document_rows(sections))
    attributed = set(dropped_lines or ())
    from .synthesis_preview import is_span_excluded

    for peer, row, owners in variant_siblings(remaining_claims, candidates, targets, rows):
        attributed.add(row.line)
        if not owners:
            continue
        if len(owners) > 1:
            for owner in owners:
                owner.ambiguous = True
            ambiguous_peers.append(peer)
            continue
        owner = owners[0]
        span = lines[row.line] if row.line and row.line in lines else None
        target_key = owner.claim.statement.target.casefold()
        target_excluded = (excluded_spans or {}).get(target_key, set())
        if (
            row.filter_kind == "note_only"
            and not (row.predicate or row.dimension or row.unrecoverable)
            and (
                (span is not None and is_span_excluded(span, target_excluded))
                or any(is_span_excluded(s, target_excluded) for s in peer.spans())
            )
        ):
            continue
        owner.peers.append(peer)
        spans = [span] if span is not None else []
        owner.add_row(row, spans or list(peer.spans()), peer)
    for row in rows:
        if row.line in attributed or not (
            row.predicate or row.dimension or row.notes or row.unrecoverable
        ):
            continue
        if len(candidates) > 1 or (structured and row.predicate):
            for candidate in candidates:
                candidate.ambiguous = True
        else:
            span = lines[row.line] if row.line in lines else None
            target_key = candidates[0].claim.statement.target.casefold()
            target_excluded = (excluded_spans or {}).get(target_key, set())
            if (
                span is not None
                and row.filter_kind == "note_only"
                and not (row.predicate or row.dimension or row.unrecoverable)
                and is_span_excluded(span, target_excluded)
            ):
                continue
            candidates[0].add_row(row, [span] if span is not None else [])
    if not mixed:
        from .verified_variant_evidence import attach_verified_metadata

        non_shorthand_claims = [
            c
            for c in remaining_claims
            if not (
                c.statement.statement_type == "definition"
                and _is_aggregate_presentation(c.statement.assertion)
            )
        ]
        ambiguous_peers.extend(attach_verified_metadata(
            non_shorthand_claims, candidates, text, lines, attributed, targets,
            frozen_formula_targets, owner_aliases or {}, excluded_spans or {},
            restricted_identifiers,
        ))
    _attach_aggregate_metadata(
        claims, formula_groups, [*structured, *candidates], rejected_ids,
        text=text, headings=headings, excluded_spans=excluded_spans, dropped_lines=dropped_lines,
    )
    return [*structured, *candidates], ambiguous_peers


def extract_sql_variant_evidence(
    claim: Claim,
    peer_claims: list[Claim],
    document_text: str | None = None,
) -> tuple[SqlVariantEvidence, list[Claim]] | None:
    pairs = source_pairs(claim)
    group = [claim, *(p for p in peer_claims if p is not claim and pairs & source_pairs(p))]
    candidates, _ = document_variants(group, document_text or "", {}, {})
    for candidate in candidates:
        if candidate.evidence.source_tables and (
            candidate.claim is claim or any(c is claim for c in candidate.corroborating)
        ):
            return candidate.evidence, candidate.peers
    return None


class VariantConflict(ValueError):
    def __init__(self, code, message, location):
        super().__init__(message)
        self.code = code
        self.location = location


def extensions(**data):
    return [dict(vendor_name="SEMANTICA", data=dict(schema_version=1, **data))]


def variant_dataset(docs, before, admitted):
    """Return a detached dataset so a failed proof never leaves a partial change."""
    table = admitted.source_table_fqn
    fields = admitted.logical_fields | admitted.partition_fields
    matches = [
        (path, model, ds)
        for path, model in docs.items()
        if path.startswith("semantic_models/")
        for ds in model["datasets"]
        if ds["source"].casefold() == table
    ]
    if len(matches) > 1:
        raise VariantConflict("DATASET_AMBIGUOUS", "多个数据集引用同一物理表", "source")
    if matches:
        path, model, original = matches[0]
        ext = original.get("nonportable_extensions")
        existing_grain = ext[0]["data"]["grain"] if ext else []
        if admitted.grain_columns and set(existing_grain) != set(admitted.grain_columns):
            raise VariantConflict("GRAIN_CONFLICT", "已有数据集粒度与证据不一致", "grain")
        dataset = dict(
            original,
            source=admitted.raw_table_fqn,
            fields=list(original["fields"]),
            metrics=list(original.get("metrics", [])),
        )
    else:
        key = digest(table)[:20]
        name = "m" + key
        path = f"semantic_models/{name}.semantic_model.yaml"
        if path in docs:
            raise VariantConflict("DATASET_AMBIGUOUS", "模型路径已被占用", "source")
        model = dict(version="0.3.0.dev0", name=name, datasets=[])
        dataset = dict(
            name="d" + key,
            source=admitted.raw_table_fqn,
            fields=[],
            metrics=[],
        )
        if admitted.grain_columns:
            dataset["nonportable_extensions"] = extensions(grain=admitted.grain_columns)
    existing = {f["name"]: f["expression"]["sql"] for f in dataset["fields"]}
    existing_physical = {sql.casefold(): name for name, sql in existing.items()}
    for physical, name in fields.items():
        exact = admitted.physical_column_casing[physical]
        if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,47}", name):
            raise VariantConflict("FIELD_CONFLICT", "逻辑字段名称无效", "fields")
        if name in existing:
            if existing[name] != exact:
                raise VariantConflict(
                    "FIELD_CONFLICT", f"已有数据集缺少一致的物理列绑定 {name}", "fields"
                )
        elif exact.casefold() in existing_physical:
            raise VariantConflict(
                "FIELD_CONFLICT", f"已有数据集已将物理列绑定至其他逻辑字段 {name}", "fields"
            )
        else:
            dataset["fields"].append(dict(name=name, expression=dict(sql=exact)))
            existing[name] = exact
            existing_physical[exact.casefold()] = name
    return path, model, dataset


def supported_dimensions(assets, model, dataset, fields):
    if not fields:
        return []
    scope = f"{model}.{dataset}"
    by_field = {}
    count = {}
    for asset in assets.values():
        if asset.kind != "binding" or asset.dataset != scope:
            continue
        binding = asset.payload
        ref = binding["concept_ref"]
        count[ref] = count.get(ref, 0) + 1
        keys = binding["fields"]
        for key in keys:
            by_field[key] = binding if len(keys) == 1 and key not in by_field else None
    result = []
    for name in fields:
        binding = by_field.get(f"{dataset}.{name}")
        if binding is None:
            continue
        ref = binding["concept_ref"]
        concept = assets.get(ref)
        if (
            concept
            and concept.kind == "concept"
            and concept.payload["ontology"] == binding["ontology"]
            and count[ref] == 1
        ):
            result.append(ref)
    return result


def _public_text(text):
    projected = " ".join(text.split())
    if validate_public_content([text, projected]):
        raise VariantConflict("PUBLIC_TEXT_UNSAFE", "公开说明含受限内容", "description")
    return projected


def variant_metric(rule, admitted, dimensions, facts):
    ref = admitted.metric_ref
    data = dict(ref=ref)
    if rule.unit != "不适用":
        data["unit"] = rule.unit
    if admitted.required_filters:
        data["required_filters"] = admitted.required_filters
    if dimensions:
        data["supported_dimensions"] = dimensions
    topic = None
    grounded = "\n\n".join(public_filter_text(f) for f in facts if f.spans and f.needs_prose)
    if grounded:
        path = f"knowledge/{ref.split(':')[1].split('__')[0]}/t{digest(ref)[:20]}.md"
        doc = parse_topic(path, f"# {rule.target}\n\n{grounded}\n")
        topic = path, doc
        data["knowledge_refs"] = [dict(ref=doc["ref"], purpose="explanation")]
    head = " · ".join(
        filter(None, (_public_text(rule.object), _public_text(rule.applicable_scope)))
    )
    description = "\n".join(
        filter(
            None, [head, *(public_filter_text(f) for f in facts if f.needs_prose and not f.spans)]
        )
    )
    return dict(
        name=ref.split("__", 1)[1],
        display_name=rule.target,
        description=description or rule.target,
        expression=dict(sql=admitted.logical_formula),
        nonportable_extensions=extensions(**data),
    ), topic
