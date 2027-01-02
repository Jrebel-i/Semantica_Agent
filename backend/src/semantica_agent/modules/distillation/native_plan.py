"""Reduce verified statements against the frozen native tree, without writing Zone C."""

import hashlib
import json
import re
import unicodedata
from collections import defaultdict, deque
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from functools import cache, partial
from graphlib import CycleError, TopologicalSorter
from itertools import product
from urllib.parse import unquote

from pydantic import ValidationError
from sqlglot import Tokenizer, exp

from semantica_agent.modules.semantics.batch_validator import BatchFileChangeInput
from semantica_agent.modules.semantics.extensions import rule_has_expression
from semantica_agent.modules.semantics.mapping_types import build_assets
from semantica_agent.modules.semantics.native import (
    BusinessRule,
    Invalid,
    PendingMetric,
    _check_business_text,
    check_scalars,
    validate_tree,
)
from semantica_agent.modules.semantics.physical import matches_value_type
from semantica_agent.modules.semantics.topics import parse_topic
from semantica_agent.semantic_audit.binding import _sql_expression
from semantica_agent.semantic_audit.case_proof import (
    has_case_fallback_hint,
    parse_case_spec,
    parse_condition_case_branch,
    prove_case_exception_coverage,
    prove_case_fallback_prose,
)
from semantica_agent.semantic_audit.grounding import unwrap_markdown_sql, validate_public_content
from semantica_agent.semantic_audit.public_text import (
    has_sensitive_content,
    has_unsafe_source_scalar,
)

from .business_formula import _normalize_formula_outside_quotes
from .evidence_identity import (
    Rule,
    Statement,
    _public_name,
    equivalent_formula_surfaces,
    evidence_fingerprint,
    overlaps,
    semantic_fingerprint,
)
from .feedback import digest
from .field_label_evidence import (
    _OBSERVATION,
    TERM_HEADERS,
    PublicFieldResolver,
    _consistent_grouping_table,
    _fence_states,
    _indented_code,
    _inside_fence,
    _original,
    _verified_lines,
    candidate_identifiers,
    capability_header,
    declared_identifiers,
    dictionary_context,
    dictionary_fields,
    dictionary_group,
    dictionary_row_separators,
    grouping_declaration,
    has_explicit_mapping,
    label_identity,
    mapping_matches_reference,
    presentation_heading,
    project_dictionary,
    project_dictionary_group,
    structural_field,
    term_reference,
    unique_dictionary_label,
    verified_claim_line,
    verified_declaration_lines,
    verified_field_labels,
)
from .filter_facts import FilterFact, project_fact, public_filter_text, verify_delivered_facts
from .formula_syntax import aggregate_operands, looks_like_aggregate, split_top_level_assignment
from .metric_admission import AdmissionOutcome, evaluate_metric_admission
from .migration_mappings import BindingOutcome, assess_definition_binding
from .migration_topics import (
    explanatory_note,
    has_obligation,
    process_units,
    route_processes,
    topic_key,
)
from .public_projection import (
    _COLUMN_WORD,
    _DIMENSION_HEADER,
    InferredDimension,
    _identifier_forms,
    _rendered,
    _restricted,
    _tokens,
    _unsafe_attributed_text,
    attributed_definition,
    attributed_fields_safe,
    disclosure_identifiers,
    equivalent_definition,
    exposes_identifier,
    frontmatter_mapping,
    grouping_field,
    has_physical_attribution,
    physical_prose_names,
    project_column_prose,
    project_frontmatter,
    project_grouping,
    project_public_prose,
)
from .semantic_decision import (
    _SQL_STRING_LITERAL,
    _clean_sql_tokens,
    _conditional,
    _single_column_name,
    outer_aggregate_kind,
    prove_case_fallback,
)
from .sql_variant_admission import (
    AdmissionBlocker,
    PinnedZoneBCatalog,
    _canonical_filter_list,
    _slug,
    is_sql_metric_expression,
    prove_sql_variant,
    rewrite_filter,
    stable_variant_metric_ref,
)
from .sql_variant_plan import (
    _BULLET,
    _MANDATORY_NOTE_HINT,
    VariantConflict,
    VariantRow,
    _equivalent_formula_groups,
    contains_abbreviated_aggregate,
    document_variants,
    is_substantive_note_condition,
    mapping_context_matches,
    public_field_names,
    source_pairs,
    structural_scope_matches,
    structured_evidence,
    supported_dimensions,
    unsafe_public_text,
    variant_dataset,
    variant_metric,
)
from .statement_identity import (
    applicable,
    formula_identity,
    rule_identity,
    same_metric,
    scenario_identity,
    window,
)
from .topic_evidence import SourceSpan, TopicBinding, signature

_AMBIGUOUS_OWNER = AdmissionBlocker(
    code="AMBIGUOUS_SIBLING_OWNER",
    message="同篇文档包含多个 SQL 变体，筛选或维度归属不唯一",
    location="siblings",
)
_METRIC_COLLISION = AdmissionBlocker(
    code="METRIC_CONFLICT", message="同一指标标识缺少一致的物理绑定或口径", location="metrics"
)
_RESTRICTIONS = AdmissionBlocker(
    code="PUBLIC_TEXT_UNSAFE",
    message="公开说明包含受限内容，须人工审校",
    location="restrictions",
)
_UNBOUND_BUSINESS_FORMULA = "暂无可公开的业务公式。"
_UNBOUND_PENDING_REASON = "固定快照缺少所需物理绑定，待补充绑定后方可取数。"
_GRAIN_PENDING_REASON = "尚未取得完整的物理粒度证明，当前只能解释业务口径。"

_SAFE_MESSAGES = {
    _AMBIGUOUS_OWNER.code: _AMBIGUOUS_OWNER.message,
    _RESTRICTIONS.code: _RESTRICTIONS.message,
    "GRAIN_UNPROVEN": "物理粒度未经固定快照证明，请核实粒度字段",
    "TABLE_NOT_FOUND": "固定快照缺少可查询的来源表",
    "COLUMN_NOT_FOUND": "固定快照缺少所需的物理列",
    "FILTER_REJECTED": "筛选条件未通过校验，请核实依据后重建",
    "TOPIC_CONFLICT": "已有专题与当前筛选段落不一致，请逐条核实内容和出处",
    "MULTI_SOURCE_UNSUPPORTED": "SQL 变体仅支持单一物理来源",
}


class ReferenceResolution(StrEnum):
    RESOLVED = "resolved"
    ABSENT = "absent"
    AMBIGUOUS = "ambiguous"


class PlanBlocker(ValueError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        reference_resolution: ReferenceResolution | None = None,
        target: str | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.reference_resolution = reference_resolution
        self.target = target


@dataclass
class Claim:
    statement: Statement
    sources: list = field(default_factory=list)
    destination: str = ""
    ref: str = ""
    reason: str = ""
    paragraph: str = ""
    paragraph_sha256: str = ""
    other: list = field(default_factory=list)
    unbound_evidence: dict = field(default_factory=dict)
    mapping_evidence: list[dict] = field(default_factory=list)
    mapping_refs: list[str] = field(default_factory=list)
    topic_owners: list[str] = field(default_factory=list)

    blocker_code: str | None = None
    diagnostics: dict[str, str] = field(default_factory=dict)
    dependency_cause: str | None = None
    delivered_facts: list[FilterFact] = field(default_factory=list)

    def route(self, destination, ref, reason, *, code=None):
        self.destination, self.ref, self.reason = destination, ref, reason
        self.blocker_code = code
        self.dependency_cause = None
        if destination not in ("review_blocker", "conflict"):
            self.diagnostics.clear()
        elif code:
            self.diagnostics.setdefault(code, reason)

    def conflict(self, candidates, *, restricted=()):
        self.other = []
        for a in candidates:
            raw_def = a.payload.get("business_formula") or a.payload.get("description") or a.name
            safe_def = (
                "口径存在业务分歧，请回读原文核对"
                if raw_def and validate_public_content(raw_def, restricted_identifiers=restricted)
                else raw_def
            )
            safe_ref = (
                f"{a.kind}:r_{digest(a.ref)[:12]}"
                if _ref_contains_restricted(a.ref, restricted)
                else a.ref
            )
            safe_path = (
                "受限资产路径" if _ref_contains_restricted(a.file_path, restricted) else a.file_path
            )
            self.other.append(dict(ref=safe_ref, path=safe_path, definition=safe_def))
        self.route(
            "conflict",
            "",
            "业务分歧 · 同名或同义定义的对象、范围、有效期或口径不唯一，请对照双方依据",
        )

    def spans(self):
        for row in self.sources:
            yield SourceSpan(**{k: row.anchor[k] for k in SourceSpan.model_fields})


def _scope(r):
    return " · ".join(
        (
            r.business_domain,
            r.object,
            "不适用" if _inherited_provenance_scope(r) else r.applicable_scope,
            r.grain,
            r.precision,
            r.effective_from or "起始不限",
            r.effective_to or "截止不限",
        )
    )


_BAD_PUBLIC_SYNTAX = re.compile(r"\]\s*[\[(]|\[\s*\]|\.md(?![a-z0-9_])", re.I | re.ASCII)


def _public_label_ok(name: str, restricted=(), *, enforce_restricted: bool = False) -> bool:
    if not name or not any(ch.isalnum() for ch in name):
        return False
    normalized = unicodedata.normalize("NFKC", name)
    if _BAD_PUBLIC_SYNTAX.search(unquote(normalized)):
        return False
    if enforce_restricted and restricted and _restricted(normalized, restricted):
        return False
    return not validate_public_content([name], restricted_identifiers=restricted)


def _heading_chains(lines):
    """Index open ATX headings by source line. Equal depths close siblings."""
    chains = {}
    stack = []
    fence = ""
    for number, raw in enumerate(lines, 1):
        line = raw.strip()
        if fence:
            if line.startswith(fence) and not line.strip(fence[0]):
                fence = ""
        elif marker := re.match(r"`{3,}|~{3,}", line):
            fence = marker[0]
        elif heading := re.fullmatch(r"(#{1,6})(?:[ \t]+(.*))?", line):
            depth = len(heading[1])
            while stack and stack[-1][0] >= depth:
                stack.pop()
            stack.append((depth, number, heading[2]))
        chains[number] = tuple(stack)
    return chains


_TABLE_TITLE = re.compile(r"(?:表\s*[:：]\s*)?([a-z_]\w*(?:\.[a-z_]\w*){1,2})", re.I | re.ASCII)


def _table_title(title):
    match = _TABLE_TITLE.fullmatch(title or "")
    return match[1] if match else None


def _dictionary_scope(rule, chains, number, allowed, formulas, physical=None):
    chain = chains[number]
    root = chain[0] if chain and chain[0][0] == 1 else None
    if root:
        title = root[2]
        if not title or not (physical or title == rule.target or structural_scope_matches(
            rule.applicable_scope, title, rule.target
        )):
            return False
        for n, other in chains.items():
            if not other or other[0][:2] != (1, n) or other[0] == root:
                continue
            name = other[0][2] or ""
            if (name == rule.target
                    or structural_scope_matches(rule.applicable_scope, name, rule.target)
                    or (physical and (_table_title(name) or "").casefold() == physical.casefold())):
                return False
    if not allowed(number) or any(
        not allowed(n) or (level != 1 and not re.fullmatch(
            r"(?:字段|数据|分类|列)(?:字典|说明|定义|分类|速查|清单|列表|总览)|字典|字段分类速查",
            title or "",
        )) for level, n, title in chain
    ):
        return False
    subject = _dictionary_subject(rule)
    for formula in formulas:
        for span in formula.spans():
            ancestors = chains.get(span.start_line, ())
            other = ancestors[0] if ancestors and ancestors[0][0] == 1 else None
            peer = _dictionary_subject(formula.statement)
            if root == other and peer != subject:
                return False
    return True


def _dictionary_public_scope(rule, table_name, chain):
    scope = rule.applicable_scope
    if not table_name:
        return scope
    if len(chain) < 2:
        return None
    heading = chain[-1][2]
    if scope == chain[0][2] or scope.casefold() == table_name.casefold():
        return heading
    if scope.casefold().startswith(table_name.casefold()):
        suffix = scope[len(table_name):]
        return heading if suffix[0].isspace() and suffix.strip() == heading else None
    if scope == rule.target or any(scope == title for _, _, title in chain[1:]):
        return scope
    return None


def _dictionary_subject(rule):
    return (rule.business_domain, rule.target.casefold(), rule.object.casefold(),
            rule.applicable_scope)


def _section_scope(rule, candidate, lines, number, formulas, chains, allowed, *, heading=None):
    owner = candidate.claim.statement
    def root_at(n):
        chain = chains[n]
        return chain[0] if chain and chain[0][0] == 1 and chain[0][1] != heading else None

    ancestors = chains[number]
    root = root_at(number)
    defaults = ("全部", "不适用")
    scope = owner.applicable_scope
    if scope not in defaults and (
        not root or not structural_scope_matches(scope, root[2], owner.target)
    ):
        return False
    if root and any(
        n == chain[0][1] and chain[0][0] == 1 and chain[0] != root
        and (
            chain[0][2] == root[2]
            or (
                scope not in defaults
                and structural_scope_matches(scope, chain[0][2], owner.target)
            )
        )
        for n, chain in chains.items() if chain
    ):
        return False
    if rule.applicable_scope not in (scope, *defaults, root[2] if root else None):
        parts = re.split(r"\s*(?:[>/＞、；;·]|→|::)\s*", rule.applicable_scope)
        titles = [title for _, _, title in ancestors]
        if root and structural_scope_matches(parts[0], root[2], owner.target):
            parts[0] = root[2]
        if not parts or not all(parts) or sum(
            titles[i:i + len(parts)] == parts for i in range(len(titles))
        ) != 1:
            return False

    def governed(number):
        return allowed(number) and root_at(number) == root and all(
            allowed(n)
            and (
                n == heading
                or (
                    level == 1
                    and (
                        owner.applicable_scope not in defaults
                        or presentation_heading(lines[n - 1], structural=True)
                    )
                )
                or (level > 1 and presentation_heading(lines[n - 1], structural=True))
            )
            for level, n, _ in chains[number]
        )

    if not governed(number):
        return False
    for span in candidate.claim.spans():
        if not 1 <= span.start_line <= span.end_line <= len(lines) or not all(
            governed(n) for n in range(span.start_line, span.end_line + 1)
        ):
            return False
    start = root[1] if root else 1
    # A span crossing the H1 boundary competes at the first line of this section.
    return not any(
        span.end_line >= start and (
            span.start_line > len(lines) or root_at(max(start, span.start_line)) == root
        )
        for claim in formulas if claim is not candidate.claim
        for span in claim.spans()
    )


_DISTRIBUTION_SCOPE = re.compile(
    r"仅|只|限|若|除外|不含|不包括|须按|必为|应当|一律|不得|禁止|"
    r"去掉|去除|剔除|排除|过滤|筛选|保留|务必|必须|先|再|后|的|须|应|作废|有效|无效|"
    r"指定|限定|删除|排斥|默认|适用|约束|满足|包含|不计|剔去|选取|选用|排掉|排去|去重"
)
_DISTRIBUTION_NOTE = (
    r"(?:口径|规则|取值|[\u3400-\u9fff]{1,3})?(?:不固定|非固定|需验证|待核实|仅参考)"
)
_DISTRIBUTION_TITLE = re.compile(
    r"#{1,6}[ \t]+(?P<title>(?:筛选|过滤|取|枚举|字段|组合|常见|历史|样本|状态|类型|来源|"
    r"(?!忽|禁|不|排|剔|去|只|仅|限|非|无|未|除)[\u3400-\u9fff][项类])?值?(?:分布|频次|频率))"
    r"(?:\( *(?P<notes>(?:(?:多值|[\u3400-\u9fff]{1,2}类)组合 *= *)?"
    rf"{_DISTRIBUTION_NOTE}(?: *, *{_DISTRIBUTION_NOTE})*) *\))?"
)


def _observation_start(lines, heading):
    first = heading + 1
    while first <= len(lines) and not lines[first - 1].strip():
        first += 1
    if first + 1 <= len(lines) and re.fullmatch(
        r"\|(?:\s*:?-+:?\s*\|){4}", lines[first].strip()
    ):
        return first + 2, first
    return first, None


def _distribution_candidate(claim, mapping_lines):
    """Reserve possible headings before ordinary restriction routing. Prove them later."""
    rule = claim.statement
    if rule.statement_type not in ("definition", "filter", "boundary"):
        return False
    text = rule.assertion.strip()
    for source in claim.sources:
        anchor = source.anchor
        lines = mapping_lines((anchor.get("doc_id"), anchor.get("version_id")))
        n = anchor.get("start_line")
        line = lines[n - 1] if type(n) is int and 1 <= n <= len(lines) else ""
        if not re.match(r" {0,3}#{1,6}[ \t]", line):
            continue
        stripped = line.strip()
        if not any(re.search(r"(分布|频次|频率)(?:[（(]|$)", s) for s in (stripped, text)):
            continue
        if rule.statement_type == "boundary" or rule.conditions or stripped != text:
            return True
        first, header = _observation_start(lines, n)
        if header or (first <= len(lines) and lines[first - 1].strip().startswith("|")):
            return True
    return False


def _descriptive_distribution(raw):
    if not re.match(r" {0,3}#{1,6}[ \t]", raw):
        return None
    title = raw.strip().translate(str.maketrans("（），＝", "(),="))
    match = _DISTRIBUTION_TITLE.fullmatch(title)
    if not match or _MANDATORY_NOTE_HINT.search(title):
        return None
    noun = re.sub(r"^(筛选|过滤)值", "", match["title"])
    clauses = {s.strip() for s in re.split("[,=]", match["notes"] or "") if s.strip()}
    if _DISTRIBUTION_SCOPE.search(noun) or any(
        _DISTRIBUTION_SCOPE.search(s.removesuffix("仅参考")) for s in clauses
    ):
        return None
    return clauses


def _distribution_heading(rule, raw, restricted):
    clauses = _descriptive_distribution(raw)
    line = raw.strip()
    title = re.fullmatch(r"#{1,6}[ \t]+(.+)", line)
    return (
        clauses is not None
        and title is not None
        and rule.assertion.strip() in (line, title[1])
        and not _restricted(unicodedata.normalize("NFKC", line), restricted)
        and all(item.strip() in clauses for item in rule.conditions)
    )


def _inferred_dimension(rule):
    if rule.statement_type not in ("definition", "boundary"):
        return None
    parts = rule.assertion.strip().splitlines()
    if parts and presentation_heading(parts[0], structural=True):
        parts = parts[1:]
    if len(parts) == 3 and re.fullmatch(r"\|(?:\s*:?-+:?\s*\|){4}", parts[1].strip()):
        del parts[1]
    if len(parts) == 2 and _DIMENSION_HEADER.fullmatch(parts[0].strip()):
        parts = parts[1:]
    elif len(rule.assertion.strip().splitlines()) != 1:
        return None
    # A bare row is only a candidate. _private_lines must prove its header.
    if len(parts) != 1:
        return None
    return re.fullmatch(
        r"\|\s*(`?)([a-z_]\w*)\1\s*\|\s*✅\s*\|\s*(?:字段)?推断\s*\|\s*[—-]\s*\|",
        parts[0].strip(),
        re.I | re.ASCII,
    )


def _private_lines(claim, lines, document_lines, heading_only, restricted):
    (source,) = claim.sources
    rows = list(_verified_lines(claim, lines, document_lines, public_only=True, source_only=source))
    numbers = tuple(span.start_line for _, span in rows)
    anchor = source.anchor
    if not numbers or numbers != tuple(range(anchor["start_line"], anchor["end_line"] + 1)):
        return
    if heading_only:
        if len(rows) == 1 and _distribution_heading(
            claim.statement, lines[numbers[0] - 1], restricted
        ):
            yield numbers
        return
    expected = [s.strip() for s in claim.statement.assertion.strip().splitlines()]
    actual = [s for s, _ in rows]
    if len(expected) == 1 and _inferred_dimension(claim.statement):
        if actual and presentation_heading(actual[0], structural=True):
            actual = actual[1:]
        if len(actual) == 3 and re.fullmatch(r"\|(?:\s*:?-+:?\s*\|){4}", actual[1]):
            del actual[1]
        if len(actual) == 2 and _DIMENSION_HEADER.fullmatch(actual[0]):
            actual = actual[1:]
        elif claim.statement.statement_type != "boundary" or len(rows) != 1:
            return  # A row-only boundary still has to prove its frozen capability header.
    if len(actual) == len(expected) + 1 and re.fullmatch(r"\|(?:\s*:?-+:?\s*\|){4}", actual[-2]):
        del actual[-2]
    if actual == expected:
        yield numbers


_TYPE_CAPTION = re.compile(
    r"(?:(?:[-*+]|\d+[.)])[ \t]+)?类型[ \t]*[:：][ \t]*(`?)([a-z][a-z0-9]*)\1", re.I | re.ASCII
)


def _technical_type(line):
    match = _TYPE_CAPTION.fullmatch(line)
    if match:
        token = match[2].upper()
        if token in {"SUM", "AVG", "COUNT", "MIN", "MAX"} or token in exp.DataType.Type.__members__:
            return token.casefold()
    return None


def _method_metadata(candidate, mapping_lines):
    """Suppress only the spurious column/label attributed to a frozen type caption."""
    for claim in candidate.claims:
        rule = claim.statement
        if (
            rule.statement_type != "definition"
            or rule.formula
            or rule.conditions
            or rule.exceptions
        ):
            continue
        methods = {
            _technical_type(s.strip().removeprefix("聚合方式："))
            for s in rule.assertion.splitlines()
        } - {None}
        if not methods:
            continue
        key = semantic_fingerprint(rule)
        for source in claim.sources:
            pair = source.anchor.get("doc_id"), source.anchor.get("version_id")
            for line, span in _verified_lines(
                claim, mapping_lines(pair), {}, public_only=True, source_only=source
            ):
                if (method := _technical_type(line)) in methods:
                    yield key, span, method


def _distribution_section(lines, chains, number, allowed, restricted):
    """Require a real heading immediately followed by a four-cell observation table."""
    if not chains[number]:
        return None
    heading = chains[number][-1][1]
    title = lines[heading - 1]
    if (
        not allowed(heading) or _descriptive_distribution(title) is None
        or _restricted(unicodedata.normalize("NFKC", title), restricted)
    ):
        return None
    first, header_line = _observation_start(lines, heading)
    if header_line:
        header = lines[header_line - 1].strip()
        if (
            not re.fullmatch(r"\|(?:[^|=<>]+\|){4}", header)
            or _MANDATORY_NOTE_HINT.search(header) or _DISTRIBUTION_SCOPE.search(header)
            or not allowed(header_line) or not allowed(header_line + 1)
        ):
            return None
    if first > len(lines) or (number != heading and number < first):
        return None
    last = max(first, number)
    if number == heading:
        while last < len(lines) and "|" in lines[last] and lines[last].strip():
            last += 1
    fields = set()
    for n in range(first, last + 1):
        row = _OBSERVATION.fullmatch(lines[n - 1].strip())
        if not allowed(n) or not row:
            return None
        fields.add(row["field"].casefold())
    return heading, fields


def _unique_field_label(resolver, reference, *, require_pinned=False):
    table = resolver.pinned_table()
    name = reference.split(".")[-1].strip('"`').casefold()
    if require_pinned and (not table or sum(c.casefold() == name for c in table.columns) != 1):
        return None
    label = resolver.resolve(reference, allow_partition_fallback=not require_pinned)
    if not label:
        return None
    identity = label_identity(label)
    if table:
        pinned = table.column_label(name)
        if require_pinned and pinned != label:
            return None
        if any(c.casefold() != name and label_identity(table.column_label(c) or "") == identity
               for c in table.columns):
            return None
    if any(item.field.casefold() != name and label_identity(item.label) == identity
           for item in resolver.labels):
        return None
    return label


def _project_capability(rule, declaration, label, field):
    public = project_grouping(rule, field, label)
    if not declaration or declaration.mode != "explained":
        return public
    name, flag, method, limit = (s.strip() for s in declaration.row[1:-1].split("|"))
    name = name.strip("`")
    explanation = declaration.explanation.removesuffix("。")
    verb = r"(?:支持|可)" if flag == "✅" else r"(?:不支持|不可|不能)"
    if limit in ("—", "无"):
        limitation = r"(?:限制栏未列出额外限制|无额外限制)"
    elif limit and not _unsafe_attributed_text(limit):
        limitation = rf"(?:限制(?:栏)?(?:为|[:：])\s*)?{re.escape(limit)}"
    else:
        return None
    match = re.fullmatch(
        rf"[ \t]*(?:[:：；;]|\r?\n)[ \t]*(?P<body>{re.escape(rule.target)}\s*{verb}按\s*"
        rf"(?P<column>(?P<tick>`?){re.escape(name)}(?P=tick))\s*(?:维度)?(?:拆解|分组)[，,]\s*"
        rf"来源为\s*(?P<method>{method})[，,]\s*{limitation})", explanation,
    )
    if match:
        # Render the SQL clause as business prose, preserving every verified qualifier.
        text = (explanation[match.start("body"):match.start("column")] + label
                + explanation[match.end("column"):match.start("method")]
                + ("分组子句" if method == "GROUP BY" else method)
                + explanation[match.end("method"):] + "。")
        return public.model_copy(update={"assertion": text})
    return None


def _declaration_identifiers(rule):
    if rule.statement_type == "filter" and "\n" in rule.assertion:
        rule = rule.model_copy(update={"statement_type": "definition"})
    return set(declared_identifiers(rule))


def _complete_filter_locations(claim, lines, document_lines):
    expected = [s.strip() for s in claim.statement.assertion.splitlines() if s.strip()]
    for source in claim.sources:
        excerpt = _original(source, lines)
        if [s.strip() for s in excerpt.splitlines() if s.strip()] != expected:
            continue
        verified = _verified_lines(
            claim, lines, document_lines, public_only=True, source_only=source
        )
        rows = [(line, span.start_line) for line, span in verified if line]
        if [line for line, _ in rows] != expected:
            continue
        numbers = tuple(n for _, n in rows)
        if numbers and numbers[-1] - numbers[0] + 1 == len(numbers):
            yield numbers


def _inherited_time(line):
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", _rendered(_BULLET.sub("", line))))
    match = re.fullmatch(
        r"(?:时间过滤:)?((?:继承|沿用)(?:外层(?:查询|WHERE)?|\w段指定)的(?:时间范围条件|区间))。?",
        text, re.I,
    )
    return match[1].casefold() if match else None


def _inheritance_lines(text):
    obligations = {}
    for line in text.splitlines():
        if key := _inherited_time(line.strip()):
            obligations.setdefault(key, line.strip())
    return obligations


def _requires_filter_proof(public):
    if public.exceptions:
        return True
    for line in public.assertion.splitlines():
        text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", _rendered(line)))
        if _MANDATORY_NOTE_HINT.search(text):
            return True
        if _inherited_time(line):
            continue
        if is_substantive_note_condition(line):
            return True
    return False


def _combined_filter(rule):
    """Split a structural declaration from prose without changing the frozen evidence."""
    lines = [line.strip() for line in rule.assertion.splitlines() if line.strip()]
    if len(lines) < 2 or rule.formula is not None:
        return None
    declaration = rule.model_copy(
        update={"statement_type": "definition", "conditions": [], "exceptions": []}
    )
    field = None
    prose = []
    for line in lines:
        if line.startswith("#"):
            if field or prose or not presentation_heading(line, structural=True):
                return None
            continue
        single = declaration.model_copy(update={"assertion": line})
        if column := structural_field(single):
            if field:
                return None
            field = column
        elif any(declared_identifiers(single)):
            return None
        else:
            prose.append(_BULLET.sub("", line).strip())
    if field and prose and all(prose):
        return field, rule.model_copy(update={"assertion": "\n".join(prose)})
    return None


def _project(text, source_text, restricted, *, allow_expression=False, strict_sql=True):
    prose = project_public_prose(
        text,
        source_text=source_text,
        restricted_identifiers=restricted,
        allow_expression=allow_expression,
        strict_sql=strict_sql,
    )
    return prose.text if prose else None


_PROVENANCE_LABEL = re.compile(
    r"命名来源|解析方式|生成方式|来源看板|extraction[ _-]?origin|confidence|置信度", re.I,
)
_PROVENANCE_KEY = re.compile(
    r"(?:来源|源|原文|文档|内容|SQL)?指纹|变体[ _-]?(?:标识符?|编号|ID)|"
    r"(?:提取|抽取|采集|提炼|来源|生成|导出)(?:来源|日期|时间|次数|数量|使用次数|使用频次|统计|使用统计)|"
    rf"{_PROVENANCE_LABEL.pattern}|"
    r"(?:source[ _-]?)?fingerprint|variant[ _-]?id|"
    r"(?:extraction|generated|exported)[ _-]?(?:origin|date|time|at|count)|"
    r"source[ _-]?usage(?:[ _-]?(?:count|stats|date))?", re.I,
)


_PROVENANCE_TOKEN = re.compile(
    rf"(?<![a-z0-9_])(?!置信度)(?:{_PROVENANCE_KEY.pattern})(?![a-z0-9_])", re.I | re.ASCII,
)
_PROVENANCE_ASSIGNMENT = re.compile(
    rf"(?:{_PROVENANCE_KEY.pattern})[ \t`*]*(?:[:：=]|为|是)", re.I,
)


def _has_provenance_assignment(value):
    if isinstance(value, dict):
        return any(map(_has_provenance_assignment, value.values()))
    if isinstance(value, (list, tuple)):
        return any(map(_has_provenance_assignment, value))
    return isinstance(value, str) and bool(
        _PROVENANCE_ASSIGNMENT.search(unicodedata.normalize("NFKC", _rendered(value)))
    )


_STATUS = r"(?:auto|manual|high|medium|low)"
_STATUS_PREFIX = re.compile(rf"`?{_STATUS}\b", re.I | re.ASCII)
_GENERATOR = r"[A-Za-z][A-Za-z0-9_.-]{0,63}"
_GENERATED = rf"由[ \t]*{_GENERATOR}[ \t]*生成于[ \t]*(?P<timestamp>[^\r\n]+)"
_BUSINESS_RELATION = re.compile(r"包含|属于|超过|在|为|执行|统计|范围|空|起|止")
_HEADER_METADATA = re.compile(
    rf"<!-- generated by {_GENERATOR}\.py"
    r"(?: \((?:LLM|AI|auto|script|bot|v(?=[0-9.]{1,23}\))[0-9]+(?:\.[0-9]+){0,3})\))? -->\n"
    rf"# (?P<title>[^\r\n]+)\n+"
    rf"> 引擎[:：][ \t]*{_GENERATOR} · 字段数[:：][ \t]*[0-9]+ · {_GENERATED}", re.I,
)


def _inherited_provenance_scope(rule):
    scope = (rule.applicable_scope or "").strip()
    if not _PROVENANCE_KEY.fullmatch(scope) or _technical_assignment(rule.assertion, scope):
        return False
    prose = _BULLET.sub("", rule.assertion.strip())
    return (
        not _provenance_text(rule.assertion)
        and not _STATUS_PREFIX.match(prose)
        and not re.fullmatch(
            r"`?(?:[\w.:%-]+|高|中|低|\d{4}年\d+月\d+日)`?。?", prose, re.ASCII
        )
        and is_substantive_note_condition(rule.assertion, standalone=True)
    )


_SOURCE_HEADINGS = r"来源|推导来源"
_PROVENANCE_HEADING = rf"(?:{_PROVENANCE_KEY.pattern}|{_SOURCE_HEADINGS})"


def _flattened_provenance(rule):
    if (rule.statement_type != "definition" or not rule.target
            or not rule.assertion.startswith(rule.target)):
        return None
    return re.fullmatch(
        rf"(?:口径变体|指标变体)?的?({_PROVENANCE_HEADING})[:：][ \t]*([^\r\n]+)",
        rule.assertion[len(rule.target):], re.I,
    )


def _contains_provenance(rule):
    flat = _flattened_provenance(rule)
    if flat and (
        _PROVENANCE_KEY.fullmatch(flat[1]) or _technical_assignment(f"{flat[1]}：{flat[2]}")
    ):
        return True
    inherited = _inherited_provenance_scope(rule)
    for key, value in rule.model_dump().items():
        if key == "applicable_scope" and inherited:
            continue
        for text in value if isinstance(value, list) else (value,):
            if isinstance(text, str) and _provenance_text(text):
                return True
    return False


def _provenance_text(text):
    if (re.search(rf"<!--\s*generated by\b|自动解析自|由\s*{_GENERATOR}\s*生成于", text, re.I)
            or _has_provenance_assignment(text) or _PROVENANCE_TOKEN.search(text)):
        return True
    for cell in re.split(r"[|\r\n；;（()），,]", text):
        key = re.split(r"[:：=]|(?:为|是)", cell.strip(" \t`*-#"), maxsplit=1)[0]
        if _PROVENANCE_KEY.fullmatch(key.strip(" `*")):
            return True
    return False


def _valid_provenance_time(value):
    if not re.fullmatch(
        r"\d{4}(?:-\d{2}-\d{2}|年\d{1,2}月\d{1,2}日)"
        r"(?:[ T]\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:?\d\d)?)?",
        value,
    ):
        return False
    try:
        if "年" in value:
            suffix = {0: "", 1: " %H:%M", 2: " %H:%M:%S"}.get(value.count(":"), "")
            datetime.strptime(value.removesuffix("Z").replace("T", " "), "%Y年%m月%d日" + suffix)
        else:
            datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def _technical_assignment(text, inherited_key=None):
    text = text.strip()
    if header := _HEADER_METADATA.fullmatch(text):
        title = header["title"]
        table = re.fullmatch(r"表[:：][ \t]*[a-z_]\w*(?:\.[a-z_]\w*){0,2}", title, re.I | re.ASCII)
        label = (re.fullmatch(r"[\w -]{1,24}", title) and title.strip()
                 and not _BUSINESS_RELATION.search(re.sub(r"\s+", "", title))
                 and not has_obligation(title) and not rule_has_expression(title))
        if (table or label) and _valid_provenance_time(header["timestamp"]):
            return "generated", text
        return None
    implicit = False
    heading = re.fullmatch(r"#{1,6}[ \t]+([^\n]+)\n[-*+][ \t]+(.+)", text)
    if heading:
        text = f"{heading[1].strip()}：{heading[2]}"
    elif inherited_key and _PROVENANCE_KEY.fullmatch(inherited_key):
        bare = _BULLET.sub("", text)
        if not _PROVENANCE_ASSIGNMENT.match(bare.lstrip("`")):
            implicit = True
            text = inherited_key + "：" + bare
    status_key = rf"{_PROVENANCE_LABEL.pattern}|{_SOURCE_HEADINGS}"
    status = re.fullmatch(
        rf"({status_key})[ \t]*[:：=][ \t]*(`?)({_STATUS})\2"
        rf"(?:[ \t]*[—–-][ \t]*(自动解析自[ \t]*{_GENERATOR}(?: SQL query)?|{_GENERATED}))?",
        _BULLET.sub("", text).removesuffix("。"), re.I,
    )
    if status:
        if status["timestamp"] and not _valid_provenance_time(status["timestamp"]):
            return None
        return status[1], (status[3], status[4]) if status[4] else status[3]
    if heading:
        return None
    match = re.fullmatch(
        rf"(`?)({_PROVENANCE_KEY.pattern})\1[ \t]*[:：=][ \t]*(`?)([^`\r\n]+)\3",
        _BULLET.sub("", text.strip()), re.I,
    )
    if not match:
        return None
    key, value = match[2].casefold(), match[4].strip()
    if key.endswith(("fingerprint", "指纹")):
        valid = re.fullmatch(r"(?:fp_[a-z0-9_-]+|[a-f0-9]{8,})", value, re.I | re.ASCII)
    elif key.startswith(("variant", "变体")):
        valid = re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", value)
    elif key.endswith(("日期", "时间", "date", "time", "_at", " at", "-at")):
        valid = _valid_provenance_time(value)
    elif implicit and key in ("置信度", "confidence"):
        valid = re.fullmatch(r"高|中|低|[0-9]+(?:\.[0-9]+)?%?", value)
    elif _PROVENANCE_LABEL.fullmatch(key):
        valid = (
            1 <= len(value) <= 24
            and re.fullmatch(r"[a-zA-Z0-9\u3400-\u9fff ]+|[0-9]+\.[0-9]+", value)
            and not _BUSINESS_RELATION.search(value)
            and not has_obligation(value)
            and not unsafe_public_text(value)
            and not rule_has_expression(value)
            and not any(
                word.upper() in Tokenizer.KEYWORDS for word in re.findall(r"[a-zA-Z]+", value)
            )
        )
    else:
        valid = key.endswith(("次数", "数量", "count")) and value.isdecimal()
    return (match[2], value) if valid else None


def is_pure_provenance_metadata(rule, source_excerpts):
    """Classify one verified assignment. NativePlan additionally requires a sibling owner."""
    if isinstance(source_excerpts, str):
        source_excerpts = (source_excerpts,)
    if (rule.statement_type not in ("definition", "enum")
            or rule.conditions or rule.exceptions or rule.formula
            or rule.effective_from or rule.effective_to or not source_excerpts
            or rule.unit != "不适用" or rule.precision != "不适用" or rule.grain != "不适用"):
        return False
    inherited_key = next((v for v in (rule.object, rule.applicable_scope)
                          if v and _PROVENANCE_KEY.fullmatch(v)), None)
    heading_matches = [
        re.fullmatch(
            rf"#{{1,6}}[ \t]+{_PROVENANCE_HEADING}\n[-*+][ \t]+(?P<body>[^\r\n]+)",
            excerpt,
            re.I,
        )
        for excerpt in source_excerpts
    ]
    heading = heading_matches[0] if all(heading_matches) and len(
        {m["body"] for m in heading_matches}
    ) == 1 else None
    if any(_indented_code(line) for excerpt in source_excerpts for line in excerpt.splitlines()):
        return False
    recovered = heading and re.sub(
        r"^[-*+][ \t]+", "", rule.assertion.strip(), count=1
    ) == heading["body"]
    if recovered:
        assignment = _technical_assignment(source_excerpts[0])
    elif rule.statement_type == "enum":
        return False
    elif flat := _flattened_provenance(rule):
        if len(source_excerpts) != 1 or not re.fullmatch(
            rf"#{{1,6}}[ \t]+{re.escape(flat[1])}\n[-*+][ \t]+{re.escape(flat[2])}",
            source_excerpts[0],
        ):
            return False
        assignment = _technical_assignment(source_excerpts[0])
    else:
        # Explicit keyed assignments retain their original equivalence proof. A bare
        # body can inherit a frozen heading only through the verbatim match above.
        assignment = _technical_assignment(rule.assertion, None if heading else inherited_key)
    if not assignment or any(
        has_obligation(v) or rule_has_expression(v) or unsafe_public_text(v)
        for v in (rule.object, rule.applicable_scope, rule.display_label) if v
    ):
        return False
    for key, value in rule.model_dump(exclude={"assertion"}).items():
        if key in ("object", "applicable_scope") and value.strip() == assignment[0]:
            continue
        if (recovered and key == "object" and re.fullmatch(
            rf"{_PROVENANCE_HEADING}(?:与{_PROVENANCE_HEADING})+", value, re.I,
        )):
            continue
        if isinstance(value, str) and _provenance_text(value):
            return False
    return all(_technical_assignment(s, inherited_key) == assignment for s in source_excerpts)


def _public_rule(rule, source_text, restricted):
    if _contains_provenance(rule):
        return None
    if _inherited_provenance_scope(rule):
        rule = rule.model_copy(update={"applicable_scope": "不适用"})
    description = rule.assertion
    if rule.statement_type == "definition" and rule.object in ("数据范围", "数据快照"):
        match = re.fullmatch(r"(数据范围|数据快照)[ \t]*=[ \t]*([^=\r\n`]+)", description)
        if match and match[1] == rule.object and match[2].strip():
            description = f"{rule.object}：{match[2].strip()}"
    # Keep the qualification from a verified two-cell field declaration. The
    # physical column is evidence, only the business label and qualifier are prose.
    if rule.statement_type == "definition" and description.startswith("|"):
        row = re.fullmatch(
            r"\|[ \t]*([A-Za-z_]\w*_[A-Za-z0-9_]+)（([^|（）\r\n]+)）[ \t]*\|([^|\r\n]+)\|",
            description,
            re.ASCII,
        )
        excerpts = (source_text,) if isinstance(source_text, str) else source_text
        if row and any(description in excerpt for excerpt in excerpts):
            description = f"{row[3].strip()}（{row[2]}）"
    projected = []
    for value in (description, *rule.conditions, *rule.exceptions):
        text = _project(value, source_text, restricted, strict_sql=False) if value else value
        if text is None:
            return None
        projected.append(text)
    split = 1 + len(rule.conditions)
    return rule.model_copy(
        update=dict(
            assertion=projected[0], conditions=projected[1:split], exceptions=projected[split:]
        )
    )


def _branch_fragment(value):
    text = unicodedata.normalize("NFKC", _rendered(value))
    text = re.sub(r"/\*.*?\*/|<!--.*?-->", " ", text, flags=re.S)
    text = " ".join(re.sub(r"[*`_~]", "", text).split())
    return re.search(
        r"\b(?:CASE\s+WHEN\b|WHEN\b.*?\bTHEN\b|THEN(?:\s+[\d'\"(-]|\b.*?\bEND\b)|ELSE(?:\b|\d))",
        text,
        re.I | re.ASCII,
    )


_SQL_COMMENT = re.compile(r"/\*|\*/|--")
_CASE_NOTE = re.compile(r"CASE\s+条件", re.I)
_BAD_ANNOTATION = re.compile(r"/\*|\*/|--|;|\(\s*[,)]|,\s*[,)]")


def _exact_expression(text, expected):
    parsed = _sql_expression(text)
    return (
        parsed is not None
        and parsed == expected
        and not any(node.comments for node in parsed.walk())
        and parsed.sql(dialect="doris") == expected.sql(dialect="doris")
    )


def _formula_branch(sql):
    # Doris attaches big_int=True even to a plain COUNT. Verify the wrapper
    # independently and retain its AST parent for contribution ownership.
    match = re.fullmatch(r"COUNT\s*\(\s*(CASE\s+WHEN\b.*\bEND)\s*\)", sql, re.I | re.S)
    if not match:
        return _conditional(sql)
    tree = _sql_expression(sql)
    branch = _conditional(match[1])
    if not branch or not isinstance(tree, exp.Count) or tree.this != branch[-1]:
        return None
    if any(k not in ("this", "big_int") and v for k, v in tree.args.items()):
        return None
    return (*branch[:-1], tree.this)


_FALLBACK_TRIGGER = re.compile(
    r"(?P<subject>(?i:WHEN)[ \t]+条件|\w*?)"
    r"(?:为假或(?:为)?未知|不成立或(?:为)?未知|未判定为真|不为真)时[ \t]*[,，]?[ \t]*"
)


_ELSE_BRANCH = r"进入\s*(?i:CASE)\s*的\s*(?i:ELSE)\s*分支"
_LIST_FAILURE = r"列表匹配条件(?:未为真|未判定?为真|不为真|为假或未知)"
_SUM_ROW = r"时\s*[,，]\s*(?:该记录|该行)"
_SUM_NOTE = re.compile(
    rf"{_ELSE_BRANCH}时|"
    rf"(?:^|[\s，,；;。])(?:当\s*)?`?[A-Za-z_]\w*`?\s*{_LIST_FAILURE}{_SUM_ROW}"
    r"(?:对[^，,。\r\n]*求和|的?(?:求和项|贡献值?))",
    re.ASCII,
)
_SUM_TRIGGER = re.compile(
    rf"(?:{_ELSE_BRANCH}{_SUM_ROW}|"
    r"(?:当\s*)?(?P<quote>`?)(?P<column>[A-Za-z_]\w*)(?P=quote)\s*"
    rf"{_LIST_FAILURE}{_SUM_ROW}"
    r"(?:对\s*(?:(?P<owner>[^，,。\r\n]+?)\s*)?求和)?)的?(?:求和项|贡献值?)为\s*",
    re.ASCII,
)


_CASE_FAILURE = r"(?i:CASE\s+WHEN)\s+条件不为\s*(?i:TRUE)\s*时\s*[,，]\s*"
_IN_FAILURE = (
    r"(?:当\s*)?(?P<column>`[A-Za-z_]\w*`|[A-Za-z_]\w*)\s*的\s*(?i:IN)\s*"
    r"(?:条件|判[断定])(?:未为真|未判定?为真|不为真|为假或未知)时\s*[,，]\s*"
)
_SUM_RESULT = (
    r"(?:对\s*(?:(?P<owner>[^，,。\r\n]+?)\s*)?(?:求和|汇总|总和)的?)?(?:求和项|贡献值?)"
)
_NATIVE_SUM_NOTE = re.compile(
    r"(?i:CASE\s+WHEN)\s*条件|的\s*(?i:IN)\s*(?:条件|判[断定])[^。；\r\n]*(?:贡献|求和项)"
)


def _paired_exclusion(text):
    predicate, marker, tail = text.partition("的记录不计入")
    _, separator, fallback = tail.partition("；")
    return bool(marker and separator and re.search(
        r"[=<>]|\b(?:IN|IS|LIKE|BETWEEN)\b|`[a-z_]\w*`|\b[a-z_]\w*_\w+\b",
        predicate, re.I | re.ASCII,
    ) and re.search(r"\b(?:ELSE|IN|CASE\s+WHEN)\b|贡献|求和项|为\s*0", fallback, re.I | re.ASCII))


def _fallback_prose(item):
    text = _SQL_STRING_LITERAL.sub("", item).strip()
    return bool(_CASE_NOTE.match(text) or _SUM_NOTE.search(text) or _NATIVE_SUM_NOTE.search(text)
                or _paired_exclusion(text) or has_case_fallback_hint(text))


def _literal_in_membership(test, column=None):
    if (not isinstance(test, exp.In) or not isinstance(test.this, exp.Column) or test.this.is_star
            or not test.expressions
            or any(test.args.get(k) is not None for k in ("query", "field", "unnest"))
            or column and column.casefold() != test.this.name.casefold()):
        return False
    for member in test.expressions:
        value = member.unnest()
        if isinstance(value, exp.Literal):
            continue
        if not (isinstance(value, exp.Neg) and isinstance(value.this, exp.Literal)
                and value.this.is_number):
            return False
    return True


def _sum_predicate(test, column):
    # Form A describes any valid single-WHEN predicate (matching W26-C);
    # Form B requires a positive, nonempty direct-column IN list.
    if not column:
        return not any(
            isinstance(node, exp.In)
            and (
                not node.expressions
                or node.args.get("query") is not None
                or node.args.get("unnest") is not None
            )
            for node in test.walk()
        )
    if not isinstance(test.this, exp.Column) or test.this.is_star:
        return False
    return bool(
        isinstance(test, exp.In) and test.expressions
        and test.args.get("query") is None and test.args.get("unnest") is None
        and column.casefold() == _single_column_name(test)
    )


def _complete_fallback(item, rule, branch, allowed_subjects, agg_kind=None, *, pinned_pair=False):
    predicate, test, fallback, _, _, case = branch
    if agg_kind is None and case.parent is not None:
        agg_kind = outer_aggregate_kind(rule.formula)
    text = item.strip()
    if "贡献" in text.replace(fallback, "") and agg_kind != "SUM":
        # A bare CASE can name its exact owner, but has no implicit additive result.
        if agg_kind is not None or "的贡献" not in text:
            return False
    # Let the shared proof decide the original wording first. A physical
    # subject in native delivery additionally requires a pinned column.
    columns = {c.name.casefold() for c in test.find_all(exp.Column)}
    if allowed_subjects is not None and not allowed_subjects and any(
        re.match(rf"(?:WHEN\s+)?{re.escape(name)}(?:条件)?(?:不|为|未)", text, re.I)
        for name in columns
    ):
        return False
    labels = {s for s in allowed_subjects or () if s.casefold() not in columns}
    pinned_column = bool(
        columns and allowed_subjects and columns <= {s.casefold() for s in allowed_subjects}
    )

    def proof(annotation):
        return prove_case_fallback(
            annotation, predicate, fallback, test, target=rule.target, object_name=rule.object,
            agg_kind=agg_kind, allowed_subjects=labels, allow_named_column=pinned_column,
        )

    # Only the new native forms require both columns to be pinned.
    pinned_sum = pinned_pair and agg_kind == "SUM"
    if prefix := re.match(_CASE_FAILURE, text) or (
        ("贡献" in text or "求和项" in text) and re.match(_IN_FAILURE, text, re.ASCII)
    ):
        column = prefix.groupdict().get("column", "").strip("`")
        if (not pinned_sum or not re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", fallback)
                or not _literal_in_membership(test, column)
                or proof(f"ELSE {fallback}") != "complete"):
            return False
        row = r"(?:该记录|该行|记录)"
        result = row + _SUM_RESULT + "为" if column else (
            rf"(?:(?i:ELSE)\s+|{row}?{_SUM_RESULT}(?:为|取))"
        )
        match = re.fullmatch(rf"{result}\s*{re.escape(fallback)}[。.]?", text[prefix.end():])
        if not match or re.search(r"对\s+(?:求和|总和|汇总)", match[0]):
            return False
        owner = match["owner"]
        return owner is None or owner.strip() in {rule.target, rule.object, *labels}
    if _SUM_NOTE.search(_SQL_STRING_LITERAL.sub("", text)):
        match = _SUM_TRIGGER.match(text)
        if (not pinned_sum or not match or not re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", fallback)
                or not _sum_predicate(test, match["column"])
                or proof(f"ELSE {fallback}") != "complete"
                or not re.fullmatch(rf"{re.escape(fallback)}[。.]?", text[match.end():])):
            return False
        if match["owner"] is None:
            return not re.search(r"对\s+求和", match[0])
        owner = match["owner"].strip()
        return bool(owner and owner in {rule.target, rule.object, *labels})
    if prefix := _CASE_NOTE.match(text):
        if not pinned_sum or not re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", fallback):
            return False
        trigger = r"未为真|未判定?为真|不为真"
        result = rf"(?i:ELSE)\s+{re.escape(fallback)}。?"
        if "贡献" in text:
            trigger += "|为假或未知"
            result = rf"(?:该记录对求和的)?贡献值?为\s*{re.escape(fallback)}。"
        return bool(re.fullmatch(rf"(?:{trigger})时\s*[,，]\s*{result}", text[prefix.end():]))
    if match := re.fullmatch(r"(?i:WHEN)\s+条件不为真时\s*[,，]\s*((?i:ELSE)\s+.+)", text):
        return pinned_sum and proof(match[1].removesuffix("。")) == "complete"
    if "的求和项为" in text:
        named = re.fullmatch(
            r"(.+?)\s*的\s*IN\s*判断未返回\s*TRUE（包括\s*FALSE\s*和\s*NULL）时"
            r"\s*[,，]\s*该行的求和项为\s*(.+)", text,
        )
        return bool(pinned_sum and named and pinned_column and proof(
            f"{named[1]} 的 IN 判定不为真时，单行贡献为 {named[2]}"
        ) == "complete")
    if "对求和的贡献值为" in text:
        return pinned_sum and proof(
            text.replace("对求和的贡献值为", "对求和的贡献为", 1)
        ) == "complete"
    coverage = proof(item)
    if coverage is not None:
        return coverage == "complete"
    # Compatibility with the older grammar. Only rewrite trigger synonyms
    # and SUM row wording, never parse the result or infer its owner here.
    normalized = re.sub(
        r"^((?i:WHEN)[ \t]+)?谓词(?=为假|不成立|未成立|未满足|为?未知|不为真|未判定)",
        r"\1条件", text,
    )
    normalized = re.sub(r"^(\w*?)(?<!条件)不为真时", r"\1条件不为真时", normalized)
    if agg_kind == "SUM":
        normalized = re.sub(
            r"^(WHEN[ \t]+)?条件未成立或为未知时[ \t]*[，,]?[ \t]*该行贡献为",
            "条件为假或为未知时，该行取值为", normalized, flags=re.I,
        )
    return normalized != text and proof(normalized) == "complete"


def _public_formula_annotations(rule, *, admitted=False, allowed_subjects=None, pinned_pair=False):
    """Only the executable formula carries proved branch metadata."""
    annotations = (*rule.conditions, *rule.exceptions)
    if not annotations:
        return rule
    if not rule.formula:
        return None if any(map(_fallback_prose, annotations)) else rule
    sql = unwrap_markdown_sql(rule.formula)
    executable_sql = admitted or is_sql_metric_expression(sql)
    branch = _formula_branch(sql)
    if not branch or not executable_sql:
        if any(_fallback_prose(item)
               or re.search(r"的记录不(?:按|计入)", _SQL_STRING_LITERAL.sub("", item))
               for item in annotations):
            return None
        if _branch_fragment(sql) and (
            not executable_sql or any(
                _FALLBACK_TRIGGER.match(item.strip()) or _branch_fragment(item)
                for item in annotations
            )
        ):
            return None
        return rule
    if _BAD_ANNOTATION.search(sql):
        return None
    predicate, test, fallback, _, _, case = branch
    inverse = None
    if isinstance(test, exp.Not):
        inverse = test.this.unnest()
    elif isinstance(test, exp.NEQ):
        inverse = exp.EQ(this=test.this.copy(), expression=test.expression.copy())
    elif isinstance(test, (exp.In, exp.EQ)):
        inverse = exp.Not(this=test.copy())
    agg_kind = outer_aggregate_kind(sql)
    operand = case.args["ifs"][0].args["true"]
    matched = 0
    unmatched = 0
    spec = parse_case_spec(sql)
    explicit_else = False
    complete_fallback = False
    complement = False
    for items, expected in ((rule.conditions, test), (rule.exceptions, inverse)):
        for item in items:
            if _SQL_COMMENT.search(item):
                return None
            if _BAD_ANNOTATION.search(item) or re.search(r"[^\S \t\r\n]", item):
                if re.search(
                    r"[A-Za-z_]|否则|贡献为|未知时|不为真|未判定|为假|不成立时", item
                ):
                    return None
                unmatched += 1
                continue
            outside = _SQL_STRING_LITERAL.sub(lambda m: " " * len(m[0]), item)
            if "的记录不计入" in outside or "的记录不按" in outside:
                if (not pinned_pair or expected is test or inverse is None or agg_kind != "SUM"
                        or not isinstance(operand, exp.Column)
                        or not re.fullmatch(r"-?\d+(?:\.\d+)?", fallback)):
                    return None
                if "的记录不计入" in outside and "；" in outside:
                    marker = outside.index("的记录不计入")
                    separator = outside.index("；")
                    expression = item[:marker]
                    owner = item[marker + len("的记录不计入"):separator]
                    second = item[separator + 1:]
                    columns = {c.name.casefold() for c in test.find_all(exp.Column)}
                    labels = {s for s in allowed_subjects or () if s.casefold() not in columns}
                    if (fallback != "0" or not _literal_in_membership(test)
                            or not _clean_sql_tokens(expression)
                            or not _exact_expression(expression, inverse)
                            or owner.strip() not in {rule.target, rule.object, *labels,
                                                     operand.sql(dialect="doris")}
                            or not _complete_fallback(second, rule, branch, allowed_subjects,
                                                      agg_kind, pinned_pair=pinned_pair)):
                        return None
                    complement = complete_fallback = True
                    matched += 1
                    continue
                name = re.escape(operand.sql(dialect="doris"))
                if "的记录不按" in outside:
                    result = rf"\s*[,，]\s*其贡献值?为\s*{re.escape(fallback)}"
                    if fallback == "0":
                        result = rf"(?:{result})?"
                    exclusion = re.fullmatch(
                        rf"(.+?)\s*的记录不按\s*{name}\s*计入{result}[。.]?", item.strip(),
                    )
                else:
                    exclusion = re.fullmatch(
                        rf"(.+?)\s*的记录不计入\s*{name}\s*[,，]\s*其贡献值为\s*"
                        rf"{re.escape(fallback)}。?", item.strip(),
                    )
                if (not exclusion or not _clean_sql_tokens(exclusion[1])
                        or not _exact_expression(exclusion[1], inverse)):
                    return None
                complement = True
                matched += 1
                continue
            if has_case_fallback_hint(outside):
                if (expected is test or not pinned_pair or not spec
                        or not prove_case_fallback_prose(spec, item)):
                    return None
                complete_fallback = True
                matched += 1
                continue
            if _complete_fallback(
                item, rule, branch, allowed_subjects, agg_kind, pinned_pair=pinned_pair,
            ):
                complete_fallback = True
                matched += 1
                continue
            if expected is test and re.search(r"\bTHEN\b", outside, re.I):
                condition = parse_condition_case_branch(item, default_else=fallback)
                if not spec or not condition or not condition.matches(spec):
                    return None
                if condition.explicit_else:
                    if (not pinned_pair or agg_kind != "SUM"
                            or not re.match(r"WHEN(?:\s|\()", item.strip(), re.I)):
                        return None
                    explicit_else = complete_fallback = True
                matched += 1
                continue
            if expected is not test and spec and prove_case_exception_coverage(
                spec, item, condition_has_explicit_else=explicit_else,
            ):
                complement = True
                complete_fallback = True
                matched += 1
                continue
            if _fallback_prose(item) or "不在指定集合内" in outside:
                return None
            if "时不计入" in item:
                if (
                    expected is not inverse or inverse is None or fallback != "0"
                    or agg_kind not in (None, "SUM") or not isinstance(operand, exp.Column)
                ):
                    return None
                expression, _, name = item.strip().rpartition("时不计入")
                if (name.strip() != operand.sql(dialect="doris")
                        or not _clean_sql_tokens(expression)):
                    return None
                if not _exact_expression(expression, inverse):
                    return None
                complement = True
                matched += 1
                continue
            if expected is not None and _exact_expression(item, expected):
                complement |= expected is inverse
                matched += 1
                continue
            if _branch_fragment(item) or re.search(
                r"为假|未知时|不成立时|不为真|未判定|否则|贡献为|\b(?:FALSE|UNKNOWN)\b", item, re.I
            ):
                return None
            unmatched += 1
    if not matched:
        return rule
    if complement and not complete_fallback:
        return None
    if unmatched or unwrap_markdown_sql(rule.assertion) != sql:
        return None
    return rule.model_copy(update={"conditions": [], "exceptions": []})


def _unsafe_branch(rule):
    values = [rule.target, rule.display_label, rule.applicable_scope, rule.business_domain]
    if isinstance(rule, Rule):
        values.extend(
            (rule.object, rule.grain, rule.unit, rule.precision, *rule.conditions, *rule.exceptions)
        )
    # Only the proved SQL itself is private. Still inspect its Markdown wrapper
    # or assignment for unrelated fragments that could reach the description.
    assertion = rule.assertion
    if isinstance(rule, Rule) and rule.statement_type == "formula" and rule.formula:
        _, sql = split_top_level_assignment(unwrap_markdown_sql(rule.formula))
        if sql and is_sql_metric_expression(sql) and not _BAD_ANNOTATION.search(sql):
            assertion = assertion.replace(sql, " ", 1)
    values.append(assertion)
    return any(_branch_fragment(value) for value in values if value)


def _metric_description(rule, excerpts, restricted):
    if rule.assertion in {rule.formula, rule.target, _public_name(rule)}:
        return ""
    text = _project(rule.assertion, excerpts, restricted)
    if text is None:
        formula_rhs = split_top_level_assignment(rule.formula)[1] if rule.formula else ""
        if (rule.formula and (rule.formula in rule.assertion or formula_rhs in rule.assertion)) or (
            rule.display_label
            and _restricted(rule.target, restricted)
            and rule.assertion.startswith(rule.target)
        ):
            # A private formula (including Markdown wrappers) or labeled physical target
            # stays evidence; only the generic aggregate description may be published.
            return ""
    return text


def _projected_entry(rule, public, concept_ref):
    entry = dict(
        ref=f"rule:{_domain(rule.business_domain)}__r{digest(rule.model_dump(exclude={'display_label'}))[:24]}",
        display_name=_public_name(public),
        description=public.assertion,
        scope=_scope(public),
        concept_refs=[concept_ref],
        conditions=public.conditions,
        exceptions=public.exceptions,
    )
    for key in ("effective_from", "effective_to"):
        if value := getattr(rule, key):
            entry[key] = value
    return entry


def _business_rule_compatible(rule: Rule, *, restricted=(), source_text="") -> bool:
    public = _public_rule(rule, source_text, restricted)
    if public is None:
        return False
    entry = _projected_entry(rule, public, "concept:domain__subject")
    if not _public_label_ok(entry["display_name"], restricted, enforce_restricted=True):
        return False
    if _restricted(entry["scope"], restricted):
        return False
    if _BAD_PUBLIC_SYNTAX.search(unquote(unicodedata.normalize("NFKC", entry["scope"]))):
        return False
    if validate_public_content(
        [
            entry["description"],
            entry["scope"],
            entry["display_name"],
            public.conditions,
            public.exceptions,
        ],
        restricted_identifiers=restricted,
    ) or any(
        rule_has_expression(value)
        for value in (
            entry["description"],
            entry["scope"],
            entry["display_name"],
            *public.conditions,
            *public.exceptions,
        )
    ):
        return False
    try:
        BusinessRule.model_validate(entry)
        check_scalars(entry)
        for key, value in entry.items():
            _check_business_text(key, json.dumps(value, ensure_ascii=False))
    except (ValidationError, Invalid):
        return False
    return True


def _business_compatible(statement: Statement, *, restricted=(), source_text="") -> bool:
    if isinstance(statement, Rule):
        if statement.statement_type != "formula":
            return _business_rule_compatible(
                statement, restricted=restricted, source_text=source_text
            )
        if not _public_label_ok(_public_name(statement), restricted):
            return False
        values = (
            _public_name(statement),
            statement.object,
            statement.applicable_scope,
        )
    elif statement.statement_type in ("process", "scenario"):
        if not _public_label_ok(_public_name(statement), restricted):
            return False
        assertion = _project(
            statement.assertion, source_text, restricted, allow_expression=True, strict_sql=False
        )
        if assertion is None:
            return False
        values = (_public_name(statement), assertion)
    else:
        return True
    return not validate_public_content(values, restricted_identifiers=restricted)


def _propagate_formula_route(primary: Claim, corroborating: list[Claim]) -> None:
    for claim in corroborating:
        claim.route(primary.destination, primary.ref, primary.reason, code=primary.blocker_code)
        claim.diagnostics.update(primary.diagnostics)
        claim.other = deepcopy(primary.other)


def _title_only(rule, text):
    if (
        not isinstance(rule, Rule)
        or not text.startswith("# ")
        or rule.conditions
        or rule.exceptions
        or rule.formula
    ):
        return False
    title = text.removeprefix("# ").strip()
    # The general note classifier treats even a bare object name as substantive.
    # Only an exact canonical repetition has no additional assertion to assess.
    return (title.casefold() in {rule.object.casefold(), rule.target.casefold()}
            and rule.assertion.strip().removeprefix("# ").strip() == title
            and not has_obligation(title))


def _matching_definition(rule, definition):
    return (
        definition.statement_type == "definition"
        and definition.target.casefold() == rule.target.casefold()
        and definition.business_domain == rule.business_domain
        and overlaps(rule.effective_from, rule.effective_to,
                     definition.effective_from, definition.effective_to)
    )


def _definition_owner(rule, candidates, mappings, *, plan, claim):
    definitions = []
    refs = {item["annotations"]["semantica"]["ref"] for item in candidates}
    contextual, canonical, objects = set(), set(), set()
    for peer, _, ref in mappings:
        definition = peer.statement
        if ref not in refs or not _matching_definition(rule, definition):
            continue
        definitions.append((peer, ref))
        if definition.object.casefold() == rule.object.casefold():
            objects.add(ref)
        if definition.applicable_scope.casefold() == rule.applicable_scope.casefold():
            contextual.add(ref)
        if definition.object.casefold() == rule.target.casefold():
            canonical.add(ref)
    matches = (objects | contextual) or canonical
    companion = plan._metadata_owners.get(id(claim))
    for peer, ref in definitions:
        if peer is companion and not objects - {ref}:
            return ref
    if len(definitions) == len(refs) == 2 and objects == refs:
        for (title, _), (body, ref) in (definitions, reversed(definitions)):
            heading, detail = title.statement, body.statement
            if (heading.conditions or heading.exceptions or heading.formula
                    or len(title.sources) != 1 or len(body.sources) != 1
                    or source_pairs(title) != source_pairs(body)
                    or any(getattr(heading, key) != getattr(detail, key)
                           for key in ("effective_from", "effective_to"))
                    or rule.applicable_scope not in (detail.applicable_scope, "全部", "不适用")
                    or heading.applicable_scope not in ("全部", "不适用", heading.assertion,
                                                        detail.applicable_scope)
                    or not is_substantive_note_condition(detail.assertion, standalone=True)):
                continue
            pair = next(iter(source_pairs(title)))
            lines = plan._mapping_lines(pair)
            first = title.sources[0].anchor["start_line"]
            if not lines or not (1 <= first <= len(lines)):
                continue
            title_text = lines[first - 1]
            detail_text = plan._equivalent_excerpts(body, single_line=False)
            if (_title_only(heading, title_text)
                    and plan._equivalent_excerpts(title) == [title_text]
                    and not _inside_fence(lines, first)
                    and detail_text == [detail.assertion.strip()]
                    and not detail_text[0].startswith("# ")
                    and detail_text[0].casefold() not in {
                        detail.object.casefold(), detail.target.casefold()
                    }
                    and not _inside_fence(lines, body.sources[0].anchor["start_line"])):
                return ref
    # A shared scope alone can tie complementary definitions. Never override an object conflict.
    if len(contextual) > 1 and not objects and len(contextual & canonical) == 1:
        matches = contextual & canonical
    if len(matches) != 1:
        raise PlanBlocker("OWNER_AMBIGUOUS", "目标归属概念不唯一，请核对定义与适用范围")
    return matches.pop()


def _extension(doc):
    return doc.setdefault("annotations", {}).setdefault("semantica", {"schema_version": 1})


def _norm_operand(name: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", name).split()).casefold()


def _target_keys(rule):
    return {
        (rule.business_domain, name.strip().casefold())
        for name in (rule.target, rule.display_label)
        if name
    }


def _aliases(asset):
    data = asset.payload
    return {
        _norm_operand(s) if asset.kind in ("metric", "pending_metric") else s.casefold()
        for s in (asset.name, data.get("name", ""), *data.get("ai_context", {}).get("synonyms", []))
        if s
    }


def _parse_scope(raw: str) -> tuple[str, str, str, str | None, str | None] | None:
    parts = (raw or "").strip().split(" · ")
    if len(parts) < 7:
        return None
    eff_from = None if parts[-2] == "起始不限" else parts[-2]
    eff_to = None if parts[-1] == "截止不限" else parts[-1]
    return parts[0], parts[1], " · ".join(parts[2:-4]), eff_from, eff_to


def _norm_scope(value: str | None) -> str | None:
    return " ".join(value.split()) if value is not None else None


def asset_applicable_scope(asset, rule=None, *, docs=None, notes=None):
    if asset.kind == "pending_metric":
        raw = (asset.payload.get("scope") or "").strip()
        if not raw:
            return None
        parsed = _parse_scope(raw)
        if parsed is not None:
            return parsed[2] if rule is None or parsed[0] == rule.business_domain else None
        return raw
    desc = asset.payload.get("description", "")
    lines = desc.split("\n")
    parsed_last = _parse_scope(lines[-1])
    if parsed_last is not None and (rule is None or parsed_last[0] == rule.business_domain):
        return parsed_last[2]
    first_line = lines[0]
    parts = first_line.split(" · ")
    if len(parts) >= 2 and (rule is None or _norm_scope(parts[0]) == _norm_scope(rule.object)):
        remainder = first_line.split(" · ", 1)[1]
        if "\n" not in desc:
            stripped = False
            if notes:
                norm_notes = _norm_scope(notes)
                if norm_notes and remainder.endswith(f" · {norm_notes}"):
                    remainder = remainder[: -(len(norm_notes) + 3)]
                    stripped = True
            if not stripped and docs:
                krefs = (asset.payload.get("nonportable_extensions") or [{}])[0].get(
                    "data", {}
                ).get("knowledge_refs") or ()
                for kref in krefs:
                    ref_id = kref.get("ref") if isinstance(kref, dict) else None
                    if not ref_id:
                        continue
                    topic_doc = next(
                        (
                            d
                            for d in docs.values()
                            if isinstance(d, dict) and d.get("ref") == ref_id and "markdown" in d
                        ),
                        None,
                    )
                    if topic_doc:
                        body = _norm_scope(
                            "\n".join(
                                ln.strip()
                                for ln in topic_doc["markdown"].splitlines()
                                if ln.strip() and not ln.lstrip().startswith("#")
                            )
                        )
                        if body and remainder.endswith(f" · {body}"):
                            remainder = remainder[: -(len(body) + 3)]
                            break
        return remainder
    return None


_OPERAND_BOUNDARY = re.compile(
    r"\$\{([^{}]+)\}|'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|`([^`]+)`|"
    r"[+*/%^(),=<>!&|?:;×÷−≤≥≠＋－＊／（），＝＜＞-]"
)


def _operands(formula: str, *, isolating: bool = False) -> frozenset[str]:
    normalized = _normalize_formula_outside_quotes(formula).rstrip().rstrip("。.;")
    lhs, expression = split_top_level_assignment(normalized)
    if lhs is None:
        # A top-level comparison on the RHS can obscure the leading assignment.
        assignment = re.match(r"^[\w\s]+=(?!=)", expression)
        if assignment:
            expression = expression[assignment.end() :]
    if looks_like_aggregate(expression):
        columns = aggregate_operands(expression)
        if columns:
            return frozenset(map(_norm_operand, columns))
        if not isolating:
            raise PlanBlocker("DEPENDENCY_UNPROVEN", "无法核实聚合公式依赖")
        # A malformed aggregate can already be blocked. Still isolate its consumers.
    # Keep spaces inside a business name. Function heads and quoted literals
    # are not metric references, and explicit references are indivisible.
    names = set()
    start = 0
    for boundary in _OPERAND_BOUNDARY.finditer(expression):
        if boundary[0] != "(":
            names.add(expression[start : boundary.start()])
        if explicit := boundary[1] or boundary[2]:
            names.add(explicit)
        start = boundary.end()
    names.add(expression[start:])
    return frozenset(
        _norm_operand(name) for name in names if any(c.isalpha() or c == "_" for c in name)
    )


def _ref_contains_restricted(value: str, restricted) -> bool:
    if not value:
        return False
    if validate_public_content(value, restricted_identifiers=restricted):
        return True
    if not restricted:
        return False
    folded = unicodedata.normalize("NFKC", value).casefold()
    _, _, body = folded.partition(":")
    parts = [p for p in (body or folded).split("__") if p]
    no_v = [re.sub(r"_(?:v[0-9a-f]{4,}|s[0-9a-f]{16,})$", "", p) for p in parts]
    cleaned = [re.sub(r"_[0-9a-f]{12}$", "", p) for p in no_v]
    for name in restricted:
        if not name:
            continue
        raw = str(name)
        token = unicodedata.normalize("NFKC", raw).casefold()
        slug = re.sub(r"[^a-z0-9]+", "_", token).strip("_")
        name_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
        for seg in (*parts, *no_v, *cleaned):
            if (token and token in seg) or (slug and len(slug) >= 2 and slug in seg):
                return True
        for seg in no_v:
            match = re.fullmatch(r"(.+)_([0-9a-f]{12})", seg)
            if match and (
                match[2] == name_hash or (slug and len(match[1]) >= 4 and slug.startswith(match[1]))
            ):
                return True
    return False


def _topic_sections_match(prior_topic, topic) -> bool:
    def sections(doc):
        return [
            (s["section_anchor"], s["heading_path"], s["content_sha256"]) for s in doc["sections"]
        ]

    return (
        prior_topic["display_name"] == topic["display_name"]
        and prior_topic["content_sha256"] == topic["content_sha256"]
        and sections(prior_topic) == sections(topic)
    )


def _contains_restricted_or_sensitive(text: str, restricted) -> bool:
    if not text:
        return False
    normalized = unicodedata.normalize("NFKC", text)
    if has_sensitive_content(normalized) or has_unsafe_source_scalar(normalized):
        return True
    return _restricted(normalized, restricted)


def _strip_background_refs(data):
    if isinstance(data, dict) and "knowledge_refs" in data:
        kept = [
            item
            for item in (data.get("knowledge_refs") or ())
            if not (isinstance(item, dict) and item.get("purpose") == "background")
        ]
        if kept:
            data["knowledge_refs"] = kept
        else:
            data.pop("knowledge_refs", None)


def _normalize_variant_metric(metric):
    copied = deepcopy({k: v for k, v in metric.items() if k not in ("display_name", "description")})
    exts = copied.get("nonportable_extensions")
    if isinstance(exts, list) and exts and isinstance(exts[0], dict):
        data = exts[0].get("data")
        if isinstance(data, dict):
            if "required_filters" in data:
                data["required_filters"] = list(
                    _canonical_filter_list(data.get("required_filters"))
                )
            _strip_background_refs(data)
    return copied


def _variant_semantic_equal(existing_metric, incoming_metric) -> bool:
    if _normalize_variant_metric(existing_metric) != _normalize_variant_metric(incoming_metric):
        return False
    left_desc = existing_metric.get("description") or ""
    right_desc = incoming_metric.get("description") or ""
    # A legacy role label adds nothing when the identical required filter is in YAML.
    if left_desc == right_desc + " · 固定条件" and incoming_metric["nonportable_extensions"][0][
        "data"
    ].get("required_filters"):
        return True
    if left_desc == right_desc or (
        "\n" not in left_desc
        and "\n" in right_desc
        and left_desc == right_desc.replace("\n", " · ")
    ):
        return True
    return left_desc == existing_metric.get("display_name") and right_desc == incoming_metric.get(
        "display_name"
    )


def _domain(domain):
    return "d" + digest(domain)[:16]


def native_concept(name, ref, label, description):
    return dict(
        concept=name,
        type="ValueType",
        extends=["String"],
        description=description,
        annotations=dict(semantica=dict(schema_version=1, ref=ref, display_name=label)),
    )


class NativePlan:
    def __init__(
        self,
        docs,
        claims,
        warehouse,
        *,
        zone_b_catalog=None,
        document_texts=None,
        document_lines=None,
        sql_variant_evidence=None,
        excluded_spans=None,
        restricted_identifiers=None,
        evidence_identifiers=(),
        dropped_filter_lines=None,
        frozen_formula_targets=(),
        dropped_doc_targets=None,
    ):
        self.dropped_doc_targets = dropped_doc_targets or {}
        self.frozen_formula_targets = frozenset(frozen_formula_targets)
        self.zone_b_catalog = zone_b_catalog
        self.document_texts = document_texts or {}
        texts = self.document_texts
        self._mapping_lines = cache(lambda pair: texts.get(pair, "").splitlines())
        self._frontmatter = cache(lambda pair: frontmatter_mapping(self._mapping_lines(pair)))
        self.document_lines = document_lines or {}
        self.excluded_spans = excluded_spans or {}
        self._excluded_indexes = {}
        self.dropped_filter_lines = dropped_filter_lines or {}
        self.restricted_identifiers = disclosure_identifiers(restricted_identifiers or ())
        self._evidence_identifiers = frozenset(disclosure_identifiers(evidence_identifiers))
        self._derived_identifiers = set()
        self._public_rules = {}
        self._metadata_owners = {}
        self._executable_lines = defaultdict(dict)
        self.variant_domains = {}
        self.sql_variant_evidence = sql_variant_evidence or {}
        self.review_blockers: list[dict] = []
        self.blocked_targets: set[str] = set()
        self.field_pairs: list[dict] = []
        self.sql_variant_refs: set[str] = set()
        self.unbound_variant_refs: set[str] = set()
        self.variant_dimension_fields: dict[str, list[str]] = {}
        self.before = docs
        self.claims = claims
        self.warehouse = warehouse
        self.bindings = []
        self.process_paragraphs = defaultdict(list)
        self.unassigned = {}
        self.physical = set()
        self.draft_concepts = defaultdict(list)
        self.draft_docs = {}
        self.augmented = set()
        self._concept_targets = {}
        self.names = defaultdict(list)
        self.reset_outputs()

    def _index_assets(self, docs):
        self.assets = build_assets(docs, include_yaml=False)
        # A generated concept belongs only to targets proved by rules that actually cite it.
        self._concept_scopes = {
            ref: [] for ref in self.assets if re.fullmatch(r"concept:[^:]+__c[0-9a-f]{20}", ref)
        }
        for item in self.assets.values():
            if item.kind != "rule":
                continue
            refs = item.payload.get("concept_refs", ())
            raw = item.payload.get("scope") or ""
            if not isinstance(refs, (list, tuple)) or not isinstance(raw, str):
                # Imported YAML may predate validation. Defer membership and parse errors to lookup.
                self._concept_scopes = dict.fromkeys(self._concept_scopes)
                break
            if parsed := _parse_scope(raw):
                for ref in refs:
                    if isinstance(ref, str) and ref in self._concept_scopes:
                        self._concept_scopes[ref].append(parsed[:3])

    def owner(self, domain):
        matches = [
            (path, doc)
            for path, doc in self.owners.items()
            if domain
            and (
                doc["name"].casefold() in (domain.casefold(), _domain(domain))
                or doc.get("description") in (domain, domain + "业务")
            )
        ]
        if len(matches) > 1:
            raise PlanBlocker("OWNER_AMBIGUOUS", "业务域命中多个本体，需核实归属")
        return matches[0] if matches else (None, None)

    def _domain_prefixes(self, domain: str) -> set[str]:
        if not domain:
            return set()
        return {
            _domain(domain),
            stable_variant_metric_ref(domain, "x").split(":")[1].split("__")[0],
            stable_variant_metric_ref(domain, "x", opaque=True).split(":")[1].split("__")[0],
        }

    def _metric_matcher(self, target: str, domain: str | None, *, match_ascii_stem: bool = False):
        # Imported assets need not be valid. Keep scope parsing behind the metric/domain checks.
        prefixes = identity = None
        expected = {}

        def matches(asset):
            nonlocal prefixes, identity
            if asset.kind not in ("metric", "pending_metric"):
                return False
            if domain:
                prefix = asset.ref.split(":")[1].split("__")[0]
                if prefixes is None:
                    prefixes = self._domain_prefixes(domain)
                if prefix not in prefixes and self.variant_domains.get(asset.ref) != domain:
                    return False
            part = asset.ref.split("__", 1)[-1]
            base = re.sub(r"_(?:v[0-9a-f]{4,}|s[0-9a-f]{16,})$", "", part)
            if identity is None:
                suffix = "_" + hashlib.sha256(target.encode("utf-8")).hexdigest()[:12]
                key = target.casefold()
                has_ascii_letter = any("a" <= ch <= "z" for ch in key)
                ascii_slug = (
                    _slug(key, fallback="m") if match_ascii_stem and has_ascii_letter else ""
                )
                identity = suffix, key, digest(key), ascii_slug
            suffix, key, undated, ascii_slug = identity
            if asset.kind == "pending_metric":
                raw = asset.payload.get("scope")
            else:
                desc = asset.payload.get("description") or ""
                raw = desc.splitlines()[-1] if desc.strip() else ""
            parsed = _parse_scope(raw or "")
            window = parsed and parsed[2:]
            if window not in expected:
                parts = {f"m{undated[:20]}"}
                if window:
                    scope, start, end = window
                    parts.add(f"m{digest(undated, scope)[:20]}")
                    if start or end:
                        dated = digest(key, start, end)
                        parts.add(f"m{dated[:20]}")
                        parts.add(f"m{digest(dated, scope)[:20]}")
                expected[window] = parts
            if part in expected[window] or base.endswith(suffix):
                return True
            if ascii_slug:
                stem, sep, hex_part = base.rpartition("_")
                if sep and len(hex_part) == 12 and all(c in "0123456789abcdef" for c in hex_part):
                    stem_limit = max(1, 48 - (len(part) - len(base)) - 13)
                    expected_stem = ascii_slug[:stem_limit].rstrip("_") or "m"
                    if stem == expected_stem:
                        letters = [idx for idx, ch in enumerate(key) if "a" <= ch <= "z"]
                        if len(letters) <= 12:
                            chars = list(key)
                            for mask in range(1 << len(letters)):
                                for bit, pos in enumerate(letters):
                                    chars[pos] = key[pos].upper() if (mask >> bit) & 1 else key[pos]
                                if (
                                    hashlib.sha256("".join(chars).encode("utf-8")).hexdigest()[:12]
                                    == hex_part
                                ):
                                    return True
                            return False
                        runs = list(re.finditer(r"[a-z]+", key))
                        if runs:
                            choices = [
                                sorted({m.group(0), m.group(0).upper(), m.group(0).capitalize()})
                                for m in runs
                            ]
                            total = 1
                            for opts in choices:
                                total *= len(opts)
                            if total <= 4096:
                                for idx, m in enumerate(runs):
                                    word = m.group(0)
                                    if 1 < len(word) <= 4:
                                        expanded = 1 << len(word)
                                        if (total // len(choices[idx])) * expanded <= 4096:
                                            total = (total // len(choices[idx])) * expanded
                                            choices[idx] = [
                                                "".join(
                                                    word[bit].upper()
                                                    if (mask >> bit) & 1
                                                    else word[bit]
                                                    for bit in range(len(word))
                                                )
                                                for mask in range(expanded)
                                            ]
                                static = [key[: runs[0].start()]]
                                for cur, nxt in zip(runs, runs[1:], strict=False):
                                    static.append(key[cur.end() : nxt.start()])
                                static.append(key[runs[-1].end() :])
                                for combo in product(*choices):
                                    parts_out = [static[0]]
                                    for token, tail in zip(combo, static[1:], strict=True):
                                        parts_out.append(token)
                                        parts_out.append(tail)
                                    if (
                                        hashlib.sha256(
                                            "".join(parts_out).encode("utf-8")
                                        ).hexdigest()[:12]
                                        == hex_part
                                    ):
                                        return True
                        if any(
                            hashlib.sha256(variant.encode("utf-8")).hexdigest()[:12] == hex_part
                            for variant in {key, key.upper(), key.title(), key.capitalize()}
                        ):
                            return True
                        # Separator-free alphanumeric names have no space-vs-underscore
                        # ambiguity on exact stems.
                        if re.fullmatch(r"[a-z0-9]+", key) and len(ascii_slug) <= stem_limit:
                            if (
                                asset.name
                                and _slug(asset.name, fallback="m")[:stem_limit].rstrip("_")
                                == expected_stem
                                and asset.name.casefold() != key
                            ):
                                return False
                            return True
                        return False
            return False

        return matches

    def _concept_matcher(self, target: str):
        folded = target.casefold()
        legacy = f"__c{digest(target)[:20]}"

        @cache
        def generated(domain, obj, scope):
            key = digest(domain, folded, obj, scope)[:20]
            return f"concept:{_domain(domain)}__c{key}"

        def belongs(asset):
            ref = asset.ref
            if ref not in self._concept_scopes:
                return True
            known = self._concept_targets.get(ref)
            if known is not None:
                return known == folded
            if ref.endswith(legacy):
                return True
            scopes = self._concept_scopes[ref]
            if scopes is None:
                scopes = [
                    parsed[:3]
                    for item in self.assets.values()
                    if item.kind == "rule"
                    and ref in item.payload.get("concept_refs", ())
                    and (parsed := _parse_scope(item.payload.get("scope") or ""))
                ]
            for scope in scopes:
                if ref == generated(*scope):
                    return True
            return False

        return belongs

    def matches(self, r, kinds, *, ignore_window=False):
        _, owner = self.owner(r.business_domain)
        refs = (
            {
                c["annotations"]["semantica"]["ref"].split(":")[1].split("__")[0]
                for c in owner["ontology"]
            }
            if owner
            else set()
        )
        refs.add(_domain(r.business_domain))
        refs.update(self._domain_prefixes(r.business_domain))
        normalize = _norm_operand if kinds <= {"metric", "pending_metric"} else str.casefold
        return list(
            {
                a.ref: a
                for name in {normalize(r.target), normalize(_public_name(r))}
                for a in self.names.get(name, [])
                if a.kind in kinds
                and (ignore_window or not isinstance(r, Rule) or applicable(r, a))
                and (
                    self.variant_domains.get(a.ref) == r.business_domain
                    or a.ref.split(":")[1].split("__")[0] in refs
                    or (owner and a.file_path in self.owners and self.owners[a.file_path] is owner)
                )
            }.values()
        )

    def _source_excerpt(self, anchor, fallback="", *, fingerprint=None):
        pair = anchor.get("doc_id"), anchor.get("version_id")
        text = fallback
        if pair in self.document_texts:
            lines = self._mapping_lines(pair)
            first, last = anchor.get("start_line"), anchor.get("end_line")
            if (
                type(first) is not int
                or type(last) is not int
                or not 1 <= first <= last <= len(lines)
            ):
                return ""
            text = "\n".join(lines[first - 1 : last])
            left, right = anchor.get("start_offset"), anchor.get("end_offset")
            if left is not None or right is not None:
                if (
                    type(left) is not int
                    or type(right) is not int
                    or not 0 <= left < right <= len(text)
                ):
                    return ""
                text = text[left:right]
        if fingerprint is not None:
            try:
                if evidence_fingerprint(anchor, text) != fingerprint:
                    return ""
            except (TypeError, ValueError):
                return ""
        return text or ""

    def _source_excerpts(self, claim) -> tuple[str, ...]:
        return tuple(
            self._source_excerpt(
                source.anchor,
                getattr(source, "text", ""),
                fingerprint=getattr(source, "fingerprint", None),
            )
            for source in claim.sources
        )

    def topic(self, domain, group, key):
        paragraphs = defaultdict(list)
        for claim in group:
            text = _project(
                claim.statement.assertion,
                self._source_excerpts(claim),
                self.restricted_identifiers,
                allow_expression=True,
                strict_sql=False,
            )
            if text is None:
                raise ValueError("专题包含受限内容")
            paragraphs[text].append(claim)
        flow = group[0].statement
        title = _public_name(flow)
        if not _public_label_ok(title, self.restricted_identifiers):
            raise ValueError("专题包含受限内容")
        path = f"knowledge/{_domain(domain)}/{key}.md"
        body = f"# {title}\n\n" + "\n\n".join(paragraphs) + "\n"
        if validate_public_content(
            [title, *paragraphs], restricted_identifiers=self.restricted_identifiers
        ):
            raise ValueError("专题包含受限内容")
        units = list(process_units(path, title, paragraphs))
        doc = parse_topic(path, body)
        if [signature(s) for s in doc["sections"]] != [identity for identity, _ in units]:
            raise PlanBlocker("EVIDENCE_MISSING", "专题段落或所属标题与原文不一致，请重新核实")
        # Keep existing Markdown intact. Consume each prior paragraph once, even
        # when several source positions carry identical text.
        old = self.before.get(path)
        if old and old["content_sha256"] != doc["content_sha256"]:
            positions = defaultdict(deque)
            sections = doc["sections"]
            for index, section in enumerate(sections):
                positions[signature(section)].append(index)
            order = []
            for section in old["sections"]:
                matches = positions[signature(section)]
                if not matches:
                    raise PlanBlocker("EVIDENCE_MISSING", "专题段落或原文已改变，需重新绑定证据")
                order.append(matches.popleft())
            added = sorted(i for remaining in positions.values() for i in remaining)
            # Independent assertions may already appear in a different manual order.
            # Never reorder steps within one assertion or append across an insertion.
            last_by_claim = {}
            for i in order:
                for claim in units[i][1]:
                    if i < last_by_claim.get(id(claim), -1):
                        raise PlanBlocker("EVIDENCE_MISSING", "专题段落顺序已改变，需重新绑定证据")
                    last_by_claim[id(claim)] = i
            if added and order != list(range(len(order))):
                raise PlanBlocker("EVIDENCE_MISSING", "专题段落顺序已改变，需重新绑定证据")
            lines = body.split("\n")
            extra = []
            for i in added:
                start = sections[i - 1]["end_line"] if i else 1
                extra.append("\n".join(lines[start : sections[i]["end_line"]]).strip("\n"))
            doc = (
                parse_topic(path, old["markdown"].rstrip("\n") + "\n\n" + "\n\n".join(extra) + "\n")
                if extra
                else old
            )
            order.extend(added)
            if [signature(s) for s in doc["sections"]] != [signature(sections[i]) for i in order]:
                raise PlanBlocker("EVIDENCE_MISSING", "专题段落所属标题已改变，需重新绑定证据")
            units = [units[i] for i in order]
        self.docs[path] = doc
        reused = old == doc
        ref = doc["ref"]
        for section, (_, cs) in zip(doc["sections"], units, strict=True):
            content_hash = section["content_sha256"]
            anchor = section["section_anchor"]
            spans = {tuple(span.model_dump().values()): span for c in cs for span in c.spans()}
            if not reused:
                self.bindings.append(
                    TopicBinding(
                        knowledge_ref=ref,
                        section_anchor=anchor,
                        content_sha256=section["content_sha256"],
                        source_evidence_refs=list(spans.values()),
                    )
                )
            for c in cs:
                children = self.process_paragraphs[id(c)]
                children.append(
                    dict(
                        section_anchor=anchor,
                        content_sha256=content_hash,
                        heading_path=section["heading_path"],
                    )
                )
                if len(children) == 1:
                    c.paragraph = ref + "#" + anchor
                    c.paragraph_sha256 = content_hash
                c.route("reuse" if reused else "topic", ref, "按原文段落绑定流程依据")
        return ref

    def mapping(self, claim, owner, concept_ref):
        if not self.warehouse or claim.statement.statement_type != "definition":
            return
        pending_tables = set()
        if self.zone_b_catalog and self.unbound_variant_refs:
            sources = {
                src
                for other in self.claims
                if other.ref in self.unbound_variant_refs
                for src in other.unbound_evidence.get("definition", {}).get("sources", ())
            }
            for src in sources:
                table = self.zone_b_catalog.resolve_table(src)
                if not isinstance(table, AdmissionBlocker):
                    pending_tables.add(table.table_fqn)
        decision = assess_definition_binding(
            self.docs,
            self.zone_b_catalog,
            self._mapping_lines,
            claim,
            owner,
            concept_ref,
            pending_tables=pending_tables,
        )
        if decision.outcome == BindingOutcome.REVIEW_REQUIRED:
            raise PlanBlocker(
                decision.reason_code or "MAPPING_UNPROVEN", decision.message
            ) from decision.cause
        if decision.outcome == BindingOutcome.BOUND:
            ref = decision.ref
            self.physical.add(ref)
            if ref not in claim.mapping_refs:
                claim.mapping_refs.append(ref)

    def _apply_mapping_types(self, mappings):
        """Follow settled bindings through their actual logical fields, including aliases."""
        mapped = {ref for claim, _, ref in mappings if claim.mapping_refs}
        if not mapped:
            return
        assets = build_assets(self.docs, include_yaml=False)
        # Integer is also Decimal-compatible. Determine exact families before widening.
        bases = ("Integer", "Decimal", "Timestamp", "Date", "Boolean", "String")
        inferred = defaultdict(set)
        physical_types = defaultdict(set)
        for binding in assets.values():
            if binding.kind != "binding" or binding.payload["concept_ref"] not in mapped:
                continue
            concept_ref = binding.payload["concept_ref"]
            concept_asset = assets[concept_ref]
            if concept_asset.payload["type"] != "ValueType":
                continue
            field = assets[f"field:{binding.dataset}.{binding.field}"]
            table = self.zone_b_catalog.resolve_table(field.table_ref)
            if isinstance(table, AdmissionBlocker):
                raise PlanBlocker("MAPPING_UNPROVEN", "无法核实映射字段所属的固定快照")
            physical = table.column_type(field.column)
            if physical is None:
                continue  # Legacy catalogs supply names only. S17 still verifies the overlay.
            base = next((kind for kind in bases if matches_value_type(physical, kind)), None)
            inferred[concept_ref].add(base)
            physical_types[concept_ref].add(physical)
        for ref, families in inferred.items():
            if len(families) != 1 or None in families:
                raise PlanBlocker("MAPPING_TYPE_CONFLICT", "固定快照列类型不一致或无法识别")
            if ref not in self._concept_targets and not all(
                matches_value_type(physical, assets[ref].payload["extends"][0])
                for physical in physical_types[ref]
            ):
                raise PlanBlocker("MAPPING_TYPE_CONFLICT", "固定快照列类型与概念值类型不一致")
        for owner in self.owners.values():
            for concept in owner["ontology"]:
                ref = concept["annotations"]["semantica"]["ref"]
                if ref in inferred and ref in self._concept_targets:
                    concept["extends"] = list(inferred[ref])

    def include_draft(self, path, doc):
        # Index uncommitted draft concepts only; drafts are never proof of a published definition.
        self.draft_docs[path] = doc
        committed = {
            c["annotations"]["semantica"]["ref"]
            for c in self.before.get(path, {}).get("ontology", [])
        }
        for concept in doc["ontology"]:
            data = concept["annotations"]["semantica"]
            if data["ref"] in committed:
                continue
            self.draft_concepts[data["display_name"].strip().casefold()].append(
                (path, doc, data["ref"])
            )

    def _public_formula_text(self, r, *, allow_business_equation=False):
        if validate_public_content(
            r.assertion,
            allow_business_equation=allow_business_equation,
            restricted_identifiers=self.restricted_identifiers,
        ):
            return _UNBOUND_BUSINESS_FORMULA
        return r.assertion

    def _metric_refs(self, key, domain, r):
        suffix = (
            digest(key, r.effective_from, r.effective_to)
            if r.effective_from or r.effective_to
            else digest(key)
        )
        prefix = f"metric:{_domain(domain)}__m"
        return prefix + suffix[:20], prefix + digest(suffix, r.applicable_scope)[:20]

    def _expected_metric_refs(self, r):
        return set(self._metric_refs(r.target.casefold(), r.business_domain, r))

    def _metric_identity_compatible(self, asset, r):
        expected = self._expected_metric_refs(r)
        if asset.ref in expected:
            return True
        if re.fullmatch(r"metric:[^:]+__m[0-9a-f]{20}", asset.ref):
            return False
        is_labeled = bool(
            r.display_label and r.display_label.strip().casefold() != r.target.strip().casefold()
        )
        return (asset.name.casefold() == r.target.casefold()) if is_labeled else True

    def _pending_formula_matches(self, stored, r, *, allow_business_equation):
        pub_formula = self._public_formula_text(r, allow_business_equation=allow_business_equation)
        if pub_formula == _UNBOUND_BUSINESS_FORMULA or stored != pub_formula:
            return False
        formula = (r.formula or "").strip()
        if not formula:
            return False
        stored_text = stored.strip()
        stored_lhs, stored_rhs = split_top_level_assignment(stored_text)
        _, rule_rhs = split_top_level_assignment(formula)
        if validate_public_content(
            rule_rhs,
            allow_business_equation=True,
            restricted_identifiers=self.restricted_identifiers,
        ):
            return False
        if stored_text == formula:
            return True
        # A verbatim business equation may end a sentence. Keep its published text intact.
        return bool(stored_lhs) and (
            stored_rhs == rule_rhs
            or (
                allow_business_equation
                and bool(rule_rhs)
                and not formula.endswith("。")
                and stored == formula + "。"
            )
        )

    def _draft_definition(self, r, concepts, concept_ref):
        keys = {r.target.strip().casefold(), _public_name(r).strip().casefold()}
        candidates = list(
            {
                (path, ref): (path, original, ref)
                for key in keys
                for path, original, ref in self.draft_concepts.get(key, [])
                if not (re.fullmatch(r"concept:[^:]+__c[0-9a-f]{20}", ref) and ref != concept_ref)
            }.values()
        )
        if not candidates:
            return None
        if len(candidates) != 1 or concepts:
            raise PlanBlocker(
                "OWNER_CONFLICT", "业务分歧 · 人工稿与已发布概念的归属不唯一，请核对定义"
            )
        path, original, ref = candidates[0]
        if path in self.docs and path not in self.augmented:
            base = self.before.get(path)
            if base is not None:
                committed = {c["annotations"]["semantica"]["ref"] for c in base.get("ontology", [])}
                stripped = deepcopy(original)
                stripped["ontology"] = [
                    c
                    for c in stripped.get("ontology", [])
                    if c["annotations"]["semantica"]["ref"] in committed
                ]
                if stripped != base or self.docs[path] != base:
                    raise PlanBlocker("DRAFT_CONFLICT", f"{path} 与人工稿存在差异，请核对文件")
            self.docs[path] = deepcopy(original)
            if path.startswith("ontology/"):
                self.owners[path] = self.docs[path]
        owner = self.docs.setdefault(path, deepcopy(original))
        if path.startswith("ontology/"):
            self.owners[path] = owner
        (concept,) = [c for c in owner["ontology"] if c["annotations"]["semantica"]["ref"] == ref]
        if (
            r.statement_type != "definition"
            or concept["description"].strip() != r.assertion.strip()
            or concept["type"] != "ValueType"
            or concept.get("extends") not in (
                ["String"], ["Integer"], ["Decimal"], ["Timestamp"], ["Date"], ["Boolean"]
            )
        ):
            raise PlanBlocker(
                "RULE_CONFLICT", "业务分歧 · 人工稿与跨篇定义不一致，请核对原文后重新分析"
            )
        self.augmented.add(path)
        return owner, ref

    def business(self, claim, mappings):
        original = claim.statement
        r = _public_rule(
            self._public_rules.get(id(claim), original),
            self._source_excerpts(claim),
            self.restricted_identifiers,
        )
        domain = r.business_domain
        path, owner = self.owner(domain)
        key = digest(
            domain, original.target.casefold(), original.object, original.applicable_scope
        )[:20]
        concept_ref = f"concept:{_domain(domain)}__c{key}"
        is_labeled = bool(
            r.display_label and r.display_label.strip().casefold() != r.target.strip().casefold()
        )
        concepts = self.matches(r, {"concept"})
        belongs = self._concept_matcher(r.target)
        if r.statement_type != "definition":
            concepts = [c for c in concepts if belongs(c)]
        if not concepts:
            if concept_ref in self.assets and self.assets[concept_ref].kind == "concept":
                concepts = [self.assets[concept_ref]]
            elif r.statement_type != "definition":
                dom_prefix = _domain(domain)
                concepts = [
                    a
                    for a in self.assets.values()
                    if a.kind == "concept"
                    and a.ref.startswith(f"concept:{dom_prefix}__c")
                    and belongs(a)
                ]
        arbitrate = id(claim) in self._metadata_owners or (
            r.statement_type != "definition" and len({
                ref for peer, _, ref in mappings
                if _matching_definition(original, peer.statement)
                and peer.statement.object.casefold() == original.object.casefold()
            }) > 1
        )
        if len(concepts) > 1 and all(c.ref in self._concept_scopes for c in concepts):
            # On replay several generated concepts can share a display name. Recompute
            # ownership, then require the exact published rule including its concept link.
            refs = {c.ref for c in concepts}
            expected_ref = concept_ref
            if r.statement_type != "definition" and (concept_ref not in refs or arbitrate):
                expected_ref = _definition_owner(
                    original, [c.payload for c in concepts], mappings, plan=self, claim=claim,
                )
            expected_entry = _projected_entry(original, r, expected_ref)
            published = self.assets.get(expected_entry["ref"])
            if (expected_ref in refs and published and published.kind == "rule"
                    and rule_identity(published.payload) == rule_identity(expected_entry)):
                concepts = [c for c in concepts if c.ref == expected_ref]
        if len(concepts) > 1:
            return claim.conflict(concepts, restricted=self.restricted_identifiers)
        if concepts and concepts[0].ref != concept_ref:
            # Non-definition generated matches have already passed the target check.
            if concepts[0].ref in self._concept_scopes:
                incompatible = r.statement_type == "definition"
            else:
                incompatible = is_labeled and concepts[0].name.casefold() != r.target.casefold()
            if incompatible:
                return claim.conflict(concepts, restricted=self.restricted_identifiers)
        draft = self._draft_definition(r, concepts, concept_ref)
        if draft:
            owner, concept_ref = draft
        if concepts:
            concept_ref = concepts[0].ref
        entry = _projected_entry(claim.statement, r, concept_ref)
        rules = self.matches(r, {"rule"})
        if not rules and entry["ref"] in self.assets and self.assets[entry["ref"]].kind == "rule":
            rules = [self.assets[entry["ref"]]]
        if rules:
            expected = [rule_identity(entry)]
            if r.object in r.assertion and r.grain == r.precision == "不适用":
                expected.append(rule_identity(dict(entry, scope=r.applicable_scope)))
            exact = [
                a
                for a in rules
                if rule_identity(a.payload) in expected
                and (
                    a.ref == entry["ref"]
                    if re.fullmatch(r"rule:[^:]+__r[0-9a-f]{24}", a.ref)
                    else (
                        not is_labeled
                        or a.ref == entry["ref"]
                        or a.name.casefold() == r.target.casefold()
                    )
                )
            ]
            if len(exact) == 1:
                mappings.append((claim, owner, concept_ref))
                return claim.route("reuse", exact[0].ref, "已发布规则的范围、条件及口径一致")
            return claim.conflict(rules, restricted=self.restricted_identifiers)
        if concepts and r.statement_type == "definition":
            if (
                concepts[0].payload["description"] == r.assertion
                and not (r.conditions or r.exceptions or r.effective_from or r.effective_to)
                and r.object in r.assertion
                and r.applicable_scope in r.assertion
            ):
                mappings.append((claim, owner, concept_ref))
                return claim.route("reuse", concept_ref, "已发布概念及适用对象一致")
            if not (
                (r.effective_from or r.effective_to)
                and self.matches(r, {"rule"}, ignore_window=True)
            ):
                return claim.conflict(concepts, restricted=self.restricted_identifiers)
        if not owner:
            name = _domain(domain)
            path = f"ontology/{name}.ontology.yaml"
            if path in self.draft_docs:
                owner = self.docs[path] = self.owners[path] = deepcopy(self.draft_docs[path])
                self.augmented.add(path)
            else:
                owner = self.docs[path] = self.owners[path] = dict(
                    version="0.3.0.dev0", name=name, description=domain, ontology=[]
                )
        elif path in self.draft_docs and path not in self.augmented:
            base = self.before.get(path)
            original = self.draft_docs[path]
            if base is None:
                raise PlanBlocker("DRAFT_CONFLICT", f"{path} 与人工稿存在差异，请核对文件")
            committed = {c["annotations"]["semantica"]["ref"] for c in base.get("ontology", [])}
            stripped = deepcopy(original)
            stripped["ontology"] = [
                c
                for c in stripped.get("ontology", [])
                if c["annotations"]["semantica"]["ref"] in committed
            ]
            if stripped != base or self.docs[path] != base:
                raise PlanBlocker("DRAFT_CONFLICT", f"{path} 与人工稿存在差异，请核对文件")
            owner = self.docs[path] = self.owners[path] = deepcopy(original)
            self.augmented.add(path)
        target_names = {r.target.casefold(), _public_name(r).casefold()}
        if arbitrate or not any(
            c["annotations"]["semantica"]["ref"] == concept_ref for c in owner["ontology"]
        ):
            same_target = []
            for item in owner["ontology"]:
                data = item.get("annotations", {}).get("semantica", {})
                ref = data.get("ref")
                known = self._concept_targets.get(ref)
                if known == r.target.casefold() or (
                    data.get("display_name", "").casefold() in target_names
                    and known is None
                    and (ref not in self.assets or belongs(self.assets[ref]))
                ):
                    same_target.append(item)
            if r.statement_type != "definition" and same_target:
                concept_ref = (
                    _definition_owner(original, same_target, mappings, plan=self, claim=claim)
                    if len(same_target) > 1 else same_target[0]["annotations"]["semantica"]["ref"]
                )
                entry = _projected_entry(claim.statement, r, concept_ref)
            else:
                concept = native_concept("C" + key, concept_ref, _public_name(r), r.assertion)
                owner["ontology"].append(concept)
                self._concept_targets[concept_ref] = r.target.casefold()
        mappings.append((claim, owner, concept_ref))
        rules = _extension(owner).setdefault("rules", [])
        if draft:
            matching = [rule for rule in rules if rule["display_name"].casefold() in target_names]
            if matching:
                if len(matching) != 1 or rule_identity(matching[0]) != rule_identity(entry):
                    raise PlanBlocker(
                        "RULE_CONFLICT", "业务分歧 · 人工稿规则与跨篇口径不一致，请核对原文"
                    )
                return claim.route("rule", matching[0]["ref"], "沿用同一草稿的概念和规则")
        same_ref_rules = [rule for rule in rules if rule["ref"] == entry["ref"]]
        if same_ref_rules:
            if len(same_ref_rules) == 1 and rule_identity(same_ref_rules[0]) == rule_identity(
                entry
            ):
                return claim.route("rule", same_ref_rules[0]["ref"], "沿用同批一致业务规则")
            raise PlanBlocker("RULE_CONFLICT", "业务分歧 · 同批规则口径不一致，请核对原文")
        rules.append(entry)
        claim.route("rule", entry["ref"], "本体概念与结构化业务规则，保留条件及例外")

    def _resolve_metric_refs(self, name: str, rule, metrics: dict[str, str]) -> set[str]:
        name = _norm_operand(name)
        matches = self._metric_matcher(name, rule.business_domain)
        frozen = {
            a.ref
            for a in self.assets.values()
            if matches(a) and (not isinstance(rule, Rule) or applicable(rule, a))
        }
        if name in metrics:
            frozen.add(metrics[name])
        aliases = self.matches(
            rule.model_copy(update={"target": name, "display_label": None}),
            {"metric", "pending_metric"},
        )
        return frozen | {
            a.ref
            for a in aliases
            if not frozen
            or not re.search(
                r"__(?:m[0-9a-f]{20}|.*_[0-9a-f]{12}(?:_(?:v[0-9a-f]{4,}|s[0-9a-f]{16,}))?)$",
                a.ref,
            )
            or matches(a)
        }

    def dependencies(self, rule, metrics):
        # Match only operands. A name on the left of '=' is never a dependency.
        found = set()
        for name in sorted(_operands(rule.formula)):
            resolved = self._resolve_metric_refs(name, rule, metrics)
            if len(resolved) > 1:
                raise PlanBlocker("DEPENDENCY_AMBIGUOUS", "依赖指标存在多个同义定义，需人工核实")
            found.update(resolved)
        if metrics[_norm_operand(rule.target)] in found:
            raise PlanBlocker("DEPENDENCY_CYCLE", "公式不能引用自身")
        return sorted(found)

    def _metric_matches(
        self,
        rule,
        *,
        match_ascii_stem: bool = False,
        legacy_ungrounded: bool = False,
        overlap_default_scope: bool = False,
    ):
        candidates = {a.ref: a for a in self.matches(rule, {"metric", "pending_metric"})}
        # Generated variant refs retain the target digest across label, filter and scope changes.
        matches = self._metric_matcher(
            rule.target, rule.business_domain, match_ascii_stem=match_ascii_stem
        )
        for asset in self.assets.values():
            if matches(asset) and applicable(rule, asset):
                candidates.setdefault(asset.ref, asset)
        for ref in self._expected_metric_refs(rule):
            asset = self.assets.get(ref)
            if asset and asset.kind in ("metric", "pending_metric") and applicable(rule, asset):
                candidates.setdefault(asset.ref, asset)
        result = []
        rule_scope = _norm_scope(rule.applicable_scope)
        for asset in candidates.values():
            asset_scope = asset_applicable_scope(asset, rule, docs=self.docs)
            norm_asset = _norm_scope(asset_scope)
            if asset_scope is None or norm_asset == rule_scope:
                result.append(asset)
                continue
            if overlap_default_scope and (
                norm_asset in ("全部", "不适用") or rule_scope in ("全部", "不适用")
            ):
                result.append(asset)
                continue
            if legacy_ungrounded and asset.kind == "metric":
                desc = asset.payload.get("description") or ""
                krefs = (
                    (asset.payload.get("nonportable_extensions") or [{}])[0]
                    .get("data", {})
                    .get("knowledge_refs")
                )
                if "\n" not in desc and not krefs and " · " in asset_scope:
                    stripped = _norm_scope(asset_scope.rsplit(" · ", 1)[0])
                    if stripped == rule_scope or (
                        overlap_default_scope and stripped in ("全部", "不适用")
                    ):
                        result.append(asset)
        return result

    def _synonym_graph(self):
        synonym_edges = defaultdict(set)
        raw_names = defaultdict(set)
        for claim in self.claims:
            rule = claim.statement
            if rule.statement_type not in (
                "formula",
                "definition",
                "filter",
                "boundary",
                "exception",
            ):
                continue
            keys = set()
            for raw in (rule.target, rule.display_label):
                if raw and raw.strip():
                    cleaned = raw.strip()
                    key = (rule.business_domain, cleaned.casefold())
                    keys.add(key)
                    raw_names[key].add(cleaned)
            if rule.statement_type == "definition":
                pair = re.fullmatch(
                    r"(.+?)(?:又称|也称|别名为?|亦称|也叫|同义词为?)(.+?)[。.]?", rule.assertion
                )
                if pair:
                    pair_entries = [
                        ((rule.business_domain, name.strip(' “”"').casefold()), name.strip(' “”"'))
                        for name in pair.groups()
                        if name.strip(' “”"')
                    ]
                    pair_keys = {k for k, _ in pair_entries}
                    if pair_keys & keys:
                        for k, raw in pair_entries:
                            keys.add(k)
                            raw_names[k].add(raw)
            for left in keys:
                for right in keys:
                    if left != right:
                        synonym_edges[left].add(right)
        return synonym_edges, raw_names

    def _expand_synonyms(self, seeds):
        synonym_edges, _ = self._synonym_graph()
        visited = set(seeds)
        queue = list(visited)
        while queue:
            current = queue.pop()
            for nxt in synonym_edges.get(current, ()):
                if nxt not in visited:
                    visited.add(nxt)
                    queue.append(nxt)
        return visited

    def _published_metric_matches(
        self,
        rule,
        *,
        kinds=("metric",),
        legacy_ungrounded: bool = False,
        overlap_default_scope: bool = False,
    ):
        allowed = set(kinds)
        found = {
            a.ref: a
            for a in self._metric_matches(
                rule,
                match_ascii_stem=True,
                legacy_ungrounded=legacy_ungrounded,
                overlap_default_scope=overlap_default_scope,
            )
            if a.kind in allowed
        }
        synonym_edges, raw_names = self._synonym_graph()
        visited = set(_target_keys(rule))
        queue = list(visited)
        while queue:
            current = queue.pop()
            for nxt in synonym_edges.get(current, ()):
                if nxt not in visited:
                    visited.add(nxt)
                    queue.append(nxt)
        for key in visited:
            domain, alias = key
            if domain != rule.business_domain:
                continue
            spellings = set(raw_names.get(key, ())) | {alias}
            if any("a" <= ch <= "z" for ch in alias):
                spellings.update((alias.upper(), alias.title()))
            for spelling in sorted(spellings):
                probe = rule.model_copy(update={"target": spelling, "display_label": None})
                for asset in self._metric_matches(
                    probe,
                    match_ascii_stem=True,
                    legacy_ungrounded=legacy_ungrounded,
                    overlap_default_scope=overlap_default_scope,
                ):
                    if asset.kind in allowed:
                        found.setdefault(asset.ref, asset)
        return list(found.values())

    def metric(self, claim, metrics):
        r = claim.statement
        if (
            not self.warehouse
            or not r.formula
            or (structured_evidence(claim) is None and r.formula not in r.assertion)
        ):
            raise PlanBlocker("EVIDENCE_MISSING", "公式缺少数仓项目或原文依据")
        is_structured = bool(structured_evidence(claim))
        domain = r.business_domain
        _, owner = self.owner(domain)
        existing = self._metric_matches(r)
        deps = self.dependencies(r, metrics)
        if existing:
            if len(existing) == 1:
                a = existing[0]
                p = a.payload
                same = (
                    self._metric_identity_compatible(a, r)
                    and p.get("scope") == _scope(r)
                    and (p.get("unit") or "不适用") == r.unit
                )
                if a.kind == "pending_metric":
                    same = (
                        same
                        and self._pending_formula_matches(
                            p["business_formula"],
                            r,
                            allow_business_equation=not is_structured,
                        )
                        and sorted(p.get("depends_on_metrics", [])) == deps
                    )
                if a.kind == "metric":
                    same = (
                        not deps
                        and self._metric_identity_compatible(a, r)
                        and (p.get("description") or "").split("\n")[0] != _UNBOUND_BUSINESS_FORMULA
                        and same_metric(r, a, _scope(r), self.assets)
                    )
                if same:
                    if a.kind == "metric" and not self._mapping_context_ok(claim):
                        self._block_claims([claim], a.ref, [_METRIC_COLLISION])
                        return
                    metrics[_norm_operand(r.target)] = a.ref
                    return claim.route("reuse", a.ref, "已发布指标及口径一致")
            return claim.conflict(existing, restricted=self.restricted_identifiers)
        ref = metrics[_norm_operand(r.target)]
        business_formula = (
            r.assertion
            if self._pending_formula_matches(
                r.assertion, r, allow_business_equation=not is_structured
            )
            else _UNBOUND_BUSINESS_FORMULA
        )
        entry = dict(
            ref=ref,
            display_name=_public_name(r),
            business_formula=business_formula,
            pending_reason="缺少可核验的物理绑定或执行条件",
            scope=_scope(r),
            depends_on_metrics=deps,
        )
        if r.unit != "不适用":
            entry["unit"] = r.unit
        public = [entry["display_name"], entry["scope"], r.unit, entry["pending_reason"]]
        try:
            if not is_structured and business_formula == _UNBOUND_BUSINESS_FORMULA:
                # Added prose must not turn unbound SQL into a harmless-looking placeholder.
                _, rhs = split_top_level_assignment(r.formula)
                PendingMetric.model_validate(dict(entry, business_formula=rhs))
            PendingMetric.model_validate(entry)
            if validate_public_content(
                public, restricted_identifiers=self.restricted_identifiers
            ) or validate_public_content(
                [entry["business_formula"]],
                allow_business_equation=not is_structured,
                restricted_identifiers=self.restricted_identifiers,
            ):
                raise PlanBlocker(
                    "BINDING_UNPROVEN", "物理字段或执行条件未核实，须补充合法业务公式或核实绑定"
                )
        except ValidationError:
            raise PlanBlocker(
                "BINDING_UNPROVEN", "物理字段或执行条件未核实，须补充合法业务公式或核实绑定"
            ) from None
        if owner is None:
            self.unassigned[ref] = entry
            return claim.route("unassigned", ref, "待归属本体，保留原公式和拟用标识")
        _extension(owner).setdefault("pending_metrics", []).append(entry)
        claim.route("pending_metrics", ref, "待绑定，不能取数")

    def scenario(self, claim, metrics):
        r = claim.statement
        _, owner = self.owner(r.business_domain)
        if not owner:
            raise PlanBlocker("DEPENDENCY_UNPROVEN", "场景须有真实归属本体", target=r.target)
        if not r.metric_names:
            raise PlanBlocker("DEPENDENCY_UNPROVEN", "场景缺少可核验的指标成员", target=r.target)
        members = []
        for name in r.metric_names:
            refs = self._resolve_metric_refs(name, r, metrics)
            if len(refs) != 1 or refs & self.unassigned.keys():
                raise PlanBlocker(
                    "DEPENDENCY_AMBIGUOUS", "场景指标缺失、歧义或尚未归属本体", target=r.target
                )
            members.extend(refs)
        ref = f"scenario:{_domain(r.business_domain)}__s{digest(r.target)[:20]}"
        description = _project(
            r.assertion,
            self._source_excerpts(claim),
            (),
            allow_expression=True,
            strict_sql=False,
        )
        if description is None or not _public_label_ok(
            _public_name(r), self.restricted_identifiers
        ):
            raise PlanBlocker("PUBLIC_TEXT_UNSAFE", "场景包含受限内容", target=r.target)
        entry = dict(
            ref=ref,
            display_name=_public_name(r),
            description=description,
            metric_groups=[dict(name="业务指标", metrics=list(dict.fromkeys(members)))],
        )
        is_labeled = bool(
            r.display_label and r.display_label.strip().casefold() != r.target.strip().casefold()
        )
        existing = self.matches(r, {"scenario"})
        if not existing and ref in self.assets and self.assets[ref].kind == "scenario":
            existing = [self.assets[ref]]
        if existing:
            if (
                len(existing) == 1
                and scenario_identity(existing[0].payload) == scenario_identity(entry)
                and (
                    existing[0].ref == ref
                    or (
                        existing[0].name.casefold() == r.target.casefold()
                        and not re.fullmatch(r"scenario:[^:]+__s[0-9a-f]{20}", existing[0].ref)
                    )
                    if is_labeled
                    else (
                        existing[0].ref == ref
                        or not re.fullmatch(r"scenario:[^:]+__s[0-9a-f]{20}", existing[0].ref)
                    )
                )
            ):
                return claim.route("reuse", existing[0].ref, "复用已发布场景")
            return claim.conflict(existing, restricted=self.restricted_identifiers)
        scenarios = _extension(owner).setdefault("scenarios", [])
        same_ref = [item for item in scenarios if item["ref"] == ref]
        if same_ref:
            if len(same_ref) == 1 and scenario_identity(same_ref[0]) == scenario_identity(entry):
                return claim.route("scenario", ref, "沿用同批一致场景")
            raise PlanBlocker("RULE_CONFLICT", "业务分歧 · 同批场景口径不一致，请核对原文")
        scenarios.append(entry)
        claim.route("scenario", ref, "场景按稳定标识引用同一指标")

    def _mapping_context_ok(self, claim):
        if structured_evidence(claim) is not None:
            return False
        grain = claim.statement.grain
        return all(
            mapping_context_matches(self.document_texts[pair], grain)
            for pair in source_pairs(claim)
            if pair in self.document_texts
        )

    def plan_metrics(self, domain, group, formulas):
        versions = defaultdict(list)
        corroborating = {}
        by_ref = {}
        rhs = {}
        for key, claims in formulas.items():
            scopes = {c.statement.applicable_scope for c in claims}
            for c, *others in _equivalent_formula_groups(claims):
                corroborating[id(c)] = others
                r = c.statement
                matches = self._metric_matches(r)
                legacy, scoped = self._metric_refs(key, domain, r)
                if len(matches) == 1 and self._metric_identity_compatible(matches[0], r):
                    ref = matches[0].ref
                elif len(scopes) > 1 or legacy in self.assets:
                    ref = scoped
                else:
                    ref = legacy
                rhs[id(c)] = split_top_level_assignment(r.formula or "")[1]
                previous = by_ref.get(ref)
                if previous is not None:
                    if (
                        looks_like_aggregate(rhs[id(c)])
                        or looks_like_aggregate(rhs[id(previous)])
                        or formula_identity(previous.statement) == formula_identity(r)
                    ):
                        self._block_claims([previous, c], ref, [_METRIC_COLLISION])
                        return
                by_ref[ref] = c
                versions[_norm_operand(key)].append((c, ref))
        for key, items in versions.items():
            for c, ref in items:
                r = c.statement
                peers = [
                    (other, other_ref)
                    for other, other_ref in items
                    if other is not c
                    and r.applicable_scope == other.statement.applicable_scope
                    and formula_identity(other.statement) != formula_identity(r)
                    and (
                        rhs[id(other)] != rhs[id(c)]
                        or not equivalent_formula_surfaces(other.statement, r)
                    )
                    and overlaps(
                        r.effective_from,
                        r.effective_to,
                        other.statement.effective_from,
                        other.statement.effective_to,
                    )
                ]
                if peers:
                    c.route(
                        "conflict",
                        "",
                        "业务分歧 · 同名指标有效期交叠且业务口径不同，请核对双方依据",
                    )
                    c.other = [
                        dict(
                            ref=other_ref,
                            path="同批原文",
                            definition=(
                                "公式口径存在业务分歧，请回读原文核对"
                                if validate_public_content(
                                    other.statement.assertion,
                                    restricted_identifiers=self.restricted_identifiers,
                                )
                                else other.statement.assertion
                            ),
                        )
                        for other, other_ref in peers
                    ]
                    continue
                metrics = {key: ref}
                operands = _operands(r.formula)
                for name, candidates in versions.items():
                    if name == key or name not in operands:
                        continue
                    active_peers = [
                        (peer, v)
                        for peer, v in candidates
                        if overlaps(
                            r.effective_from,
                            r.effective_to,
                            peer.statement.effective_from,
                            peer.statement.effective_to,
                        )
                    ]
                    if any(peer.destination == "conflict" for peer, _ in active_peers):
                        return
                    if len(active_peers) != 1:
                        raise PlanBlocker("DEPENDENCY_PERIOD", "指标依赖的有效期缺失或有歧义")
                    metrics[name] = active_peers[0][1]
                self.metric(c, metrics)
                if self.review_blockers:
                    return
        for items in versions.values():
            for c, _ in items:
                _propagate_formula_route(c, corroborating[id(c)])
        # Resolve scenarios only after build() has isolated conflicting metrics
        # and all their aliases. The current asset index still holds the old model.
        if any(c.destination == "conflict" for items in versions.values() for c, _ in items):
            return
        if by_ref:
            # Use the settled refs, after period selection, alias resolution and reuse.
            _, owner = self.owner(domain)
            root = (owner or {}).get("annotations", {}).get("semantica", {})
            graph = TopologicalSorter()
            for entry in (*root.get("pending_metrics", []), *self.unassigned.values()):
                graph.add(entry["ref"], *entry.get("depends_on_metrics", []))
            try:
                graph.prepare()
            except CycleError as exc:
                raise PlanBlocker("DEPENDENCY_CYCLE", "指标公式存在循环依赖") from exc
        for c in group:
            if c.statement.statement_type == "scenario":
                if any(
                    len(versions.get(_norm_operand(name), [])) > 1
                    for name in c.statement.metric_names
                ):
                    raise PlanBlocker(
                        "DEPENDENCY_PERIOD", "场景引用多个时期的同名指标，须明确有效期"
                    )
                self.scenario(
                    c,
                    {
                        key: values[0][1]
                        for key, values in versions.items()
                        if values[0][0].destination in ("metric", "pending_metrics", "reuse")
                    },
                )

    def _ensure_unbound_owner(self, rule):
        path, owner = self.owner(rule.business_domain)
        if owner is not None:
            return owner
        name = _domain(rule.business_domain)
        path = f"ontology/{name}.ontology.yaml"
        if path in self.docs or rule.object in ("", "不适用"):
            raise VariantConflict("OWNER_CONFLICT", "缺少唯一业务概念", "ontology")
        for value in (rule.object, rule.business_domain):
            try:
                check_scalars(value)
                _check_business_text("ontology", value)
            except Invalid as exc:
                raise VariantConflict("OWNER_CONFLICT", str(exc), "ontology") from exc
        key = digest(rule.object)[:20]
        concept_ref = f"concept:{name}__c{key}"
        concept = native_concept("C" + key, concept_ref, rule.object, rule.object)
        self._concept_targets[concept_ref] = rule.object.casefold()
        self.docs[path] = self.owners[path] = dict(
            version="0.3.0.dev0", name=name, description=rule.business_domain, ontology=[concept]
        )
        return self.docs[path]

    def _variant_ref(self, domain, target, filters=None, *, scope=None, canonicalize=True):
        opaque = validate_public_content(
            [domain, target], restricted_identifiers=self.restricted_identifiers
        )
        return stable_variant_metric_ref(
            domain,
            target,
            filters,
            variant_scope=scope,
            opaque=bool(opaque),
            canonicalize=canonicalize,
        )

    def _variant_topic(self, path, topic, reused, *, required=False):
        previous = self.docs.get(path)
        if previous is None:
            if not required or path in self.docs:
                return topic
        elif previous == topic or (reused and _topic_sections_match(previous, topic)):
            return previous
        raise VariantConflict("TOPIC_CONFLICT", "已有专题与说明不一致", "knowledge_refs")

    def _bind_variant(self, topic, section, spans):
        anchor = section["section_anchor"]
        for old in self.bindings:
            if old.knowledge_ref == topic["ref"] and old.section_anchor == anchor:
                spans.update({tuple(s.model_dump().values()): s for s in old.source_evidence_refs})
                self.bindings.remove(old)
                break
        self.bindings.append(
            TopicBinding(
                knowledge_ref=topic["ref"],
                section_anchor=anchor,
                content_sha256=section["content_sha256"],
                source_evidence_refs=[spans[key] for key in sorted(spans)],
            )
        )

    def _structural_line_allowed(self, rule, pair, number):
        return self._frozen_line(pair, number) and self._label_line_allowed(rule, pair, number)

    def _frozen_line(self, pair, number):
        index = self.document_lines.get(pair)
        if self.document_lines and index is None:
            return False
        if index is not None and index.get(number) != SourceSpan(
            doc_id=pair[0], version_id=pair[1], start_line=number, end_line=number
        ):
            return False
        return number not in self.dropped_filter_lines.get(pair, ())

    def _label_line_allowed(self, rule, pair, number):
        from .synthesis_preview import _line_index, is_span_excluded

        if number in self.dropped_filter_lines.get(pair, ()):
            return False
        key = rule.target.casefold()
        excluded = self.excluded_spans.get(key, ())
        if not excluded:
            return True
        index = self._excluded_indexes.get(key)
        if index is None:
            index = self._excluded_indexes[key] = _line_index(
                s for s in excluded if isinstance(s[2], int) and isinstance(s[3], int)
            )
        return not is_span_excluded((*pair, number, number), excluded, index)

    def _equivalent_excerpts(
        self, claim, *, check_excluded=True, single_line=True, claim_line=None,
    ):
        project = claim.sources[0].anchor.get("project_id")
        if not isinstance(project, str) or not project.strip():
            return ()
        excerpts = []
        for source in claim.sources:
            if source.anchor.get("project_id") != project:
                return ()
            pair = source.anchor.get("doc_id"), source.anchor.get("version_id")
            lines = self._mapping_lines(pair)
            if not lines:
                return ()
            rows = [
                text for text, span in _verified_lines(
                    claim, lines, self.document_lines.get(pair, {}),
                    public_only=True, source_only=source,
                ) if (
                    self._structural_line_allowed(claim.statement, pair, span.start_line)
                    if check_excluded
                    else self._frozen_line(pair, span.start_line)
                )
            ]
            original = _original(source, lines)
            if not rows or rows != [line.strip() for line in original.splitlines()]:
                return ()
            if single_line and len(rows) != 1:
                if (not claim_line or not check_excluded or len(claim.sources) != 1
                        or verified_claim_line(claim, source, lines) != claim_line):
                    return ()
                original = lines[claim_line - 1]
            excerpts.append(original.strip())
        return excerpts

    def _project_attribution(self, claim, attribution):
        if has_explicit_mapping(claim) and not mapping_matches_reference(
            claim, attribution.reference
        ):
            return
        public = claim.statement.model_copy(update={"assertion": attribution.description})
        if attributed_fields_safe(public, self.restricted_identifiers):
            self._public_rules[id(claim)] = public

    def _metadata_companion(self, claim, excerpts, by_source, restricted):
        if len(claim.sources) != 1 or claim.statement.statement_type != "definition":
            return None
        source = claim.sources[0]
        peers = by_source.get(source.fingerprint, ())
        if len(peers) != 2:
            return None
        other = peers[0] if peers[1] is claim else peers[1]
        rule = other.statement
        if (other is claim or len(other.sources) != 1 or other.sources[0].anchor != source.anchor
                or not isinstance(rule, Rule)
                or rule.statement_type not in ("exception", "boundary")
                or other.blocker_code or self._equivalent_excerpts(other) != excerpts
                or not _business_compatible(rule, restricted=restricted, source_text=excerpts)):
            return None
        return other

    def _project_metadata_paths(self, claim, restricted_folded, by_source):
        rule = claim.statement
        if not claim.sources or not any(
            "`" in s and "." in s for s in (rule.assertion, *rule.conditions)
        ):
            return
        pairs = source_pairs(claim)
        if len(pairs) != 1:
            return
        pair = next(iter(pairs))
        block = self._frontmatter(pair)
        if not block:
            return
        end, metadata = block
        excerpts = self._equivalent_excerpts(claim, single_line=False)
        lines = self._mapping_lines(pair)
        if not excerpts or any(
            source.anchor["start_line"] <= end
            or any(
                _inside_fence(lines, number)
                for number in range(source.anchor["start_line"], source.anchor["end_line"] + 1)
            )
            for source in claim.sources
        ):
            return
        if not all(self._structural_line_allowed(rule, pair, n) for n in range(1, end + 1)):
            return
        restricted = restricted_folded()
        companion = self._metadata_companion(claim, excerpts, by_source, restricted)
        public = project_frontmatter(rule, excerpts, metadata, restricted)
        if not public and companion:
            public = project_frontmatter(
                rule, excerpts, metadata, restricted, companion=companion.statement,
            )
            if public:
                self._metadata_owners[id(companion)] = claim
        if public:
            self._public_rules[id(claim)] = public

    def _corroborated_table(self, rule, pair, lines, names, term_owners, chain):
        """Use complete frozen declarations only for label lookup, never as a mapping."""
        ident = r"[A-Za-z_][A-Za-z_0-9]*"
        table = rf"{ident}(?:\.{ident}){{1,2}}"
        qualified = re.compile(
            rf"(?<![\w.])(`?)({table})\.({ident})\1(?!\w|\.\w)", re.ASCII
        )
        roles = {
            "名称": "target", "指标名称": "target", "概念名称": "target", "目标": "target",
            "适用范围": "scope", "范围": "scope", "来源表": "table", "数据表": "table",
            "表": "table", "来源字段": "column", "物理字段": "column", "字段": "column",
            "列": "column", "来源列": "column", "table": "table", "column": "column",
            "指标": "target", "概念": "target", "业务域": "domain", "表名": "table",
            "字段名": "column", "列名": "column", "物理表": "table", "来源表名": "table",
            "target": "target", "scope": "scope", "domain": "domain",
            "物理列": "column", "数据列": "column",
        }
        found = defaultdict(set)
        mentioned = set()

        @cache
        def resolve(source):
            pinned = self.zone_b_catalog.resolve_table(source)
            if isinstance(pinned, AdmissionBlocker):
                return None, set()
            return pinned.table_fqn, {c.casefold() for c in pinned.columns}

        def record(values):
            for key in ("column", "table"):
                if quoted := re.fullmatch(r"`([^`]+)`", values.get(key, "")):
                    values[key] = quoted[1]
            if match := qualified.fullmatch(values.get("column", "")):
                if "table" in values and values["table"] != match[2]:
                    return False
                values.update(table=match[2], column=match[3])
            column = values.get("column", "").casefold()
            if column not in names:
                return not any(token in names for token in re.findall(ident, column))
            source = values.get("table", "")
            if (not re.fullmatch(table, source)
                    or values.get("target", rule.target) != rule.target
                    or values.get("scope", rule.applicable_scope) != rule.applicable_scope
                    or values.get("domain", rule.business_domain) != rule.business_domain):
                return False
            pinned, columns = resolve(source)
            if column not in columns:
                return False
            found[column].add(pinned)
            return True

        def cells(line):
            if line.startswith("|") or line.endswith("|"):
                if not (line.startswith("|") and line.endswith("|")):
                    return ["", line]
                return [c.strip() for c in line[1:-1].split("|")]
            if match := re.fullmatch(r"([^:：]+)[:：]\s*(.+)", line):
                return list(match.groups())
            return []

        def eligible(n):
            return (not _indented_code(lines[n - 1])
                    and self._structural_line_allowed(rule, pair, n))

        def block_valid(rows):
            if not any(token.casefold() in names for _, row in rows for cell in row
                       for token in re.findall(ident, cell)):
                return True
            if not all(eligible(n) for n, _ in rows):
                return False
            if tuple(rows[0][1]) in TERM_HEADERS:
                subject = (rule.target, rule.business_domain, rule.applicable_scope)
                if (len(rows) < 3 or len(rows[1][1]) != 2
                        or any(not lines[n - 1].strip().startswith("|") for n, _ in rows)
                        or not all(re.fullmatch(r":?-{3,}:?", c) for c in rows[1][1])):
                    return False
                for n, row in rows[2:]:
                    if len(row) != 2 or not all(row):
                        return False
                    if not any(t.casefold() in names for t in re.findall(ident, row[1])):
                        continue
                    owners = term_owners.get((pair, n), ())
                    if len(owners) != 1:
                        return False
                    declared, ancestry = next(iter(owners))
                    if (declared != subject or (not ancestry and chain)
                            or chain[:len(ancestry)] != ancestry
                            or not qualified.fullmatch(row[1])
                            or not record({"target": row[0], "column": row[1]})):
                        return False
                return True
            if any((pair, n) in term_owners for n, _ in rows):
                return False
            header = [roles.get(key.casefold()) for key in rows[0][1]]
            if "column" in header and all(header):
                if len(set(header)) != len(header) or len(rows) == 1:
                    return False
                for _, row in rows[1:]:
                    if len(row) != len(header):
                        return False
                    if all(re.fullmatch(r":?-{3,}:?", cell) for cell in row):
                        continue
                    if not record(dict(zip(header, row, strict=True))):
                        return False
                return True
            values = {}
            for n, row in rows:
                if len(row) != 2:
                    return False
                key, value = row
                role = roles.get(key.casefold())
                if not role and qualified.fullmatch(value):
                    if "|" in lines[n - 1] and "scope" not in values:
                        return False
                    if values.get("target", key) != key:
                        return False
                    values["target"] = key
                    role = "column"
                if not role or role in values or not value:
                    return False
                values[role] = value
            return "column" in values and record(values)

        rows = []
        for number, (line, fenced) in enumerate(_fence_states([*lines, ""]), 1):
            if fenced:
                line = ""
            # Inline references can veto a proof but cannot establish one.
            for match in qualified.finditer(line.replace("`", "")):
                if match[3].casefold() in names:
                    pinned, columns = resolve(match[2])
                    if match[3].casefold() not in columns:
                        return None
                    mentioned.add(pinned)
            line = _BULLET.sub("", line)
            row = cells(line) if not line.startswith("#") else []
            if row:
                rows.append((number, row))
                continue
            match = qualified.fullmatch(line.removesuffix("。"))
            if match and match[3].casefold() in names:
                if rows:
                    rows.append((number, ["来源字段", line.removesuffix("。")]))
                    continue
                if not eligible(number) or not record({"table": match[2], "column": match[3]}):
                    return None
                continue
            if rows:
                if not block_valid(rows):
                    return None
                rows.clear()
        if found.keys() != names:
            return None
        tables = mentioned.union(*found.values())
        return tables.pop() if len(tables) == 1 else None

    def _prepare_public_fields(self, candidates, variants):
        @cache
        def catalog_names() -> frozenset[str]:
            if not self.zone_b_catalog:
                return frozenset()
            names = {part.casefold() for table in self.zone_b_catalog.excluded_tables
                     for part in table.split(".")}
            names.update(
                name.casefold() for table in self.zone_b_catalog.tables
                for name in (*table.table_fqn.split("."), *table.columns)
            )
            return frozenset(names)

        @cache
        def restricted_folded() -> frozenset[str]:
            return catalog_names().union(name.casefold() for name in self.restricted_identifiers)

        def claim_restricted(claim) -> frozenset[str]:
            active = {name.casefold() for name in self.restricted_identifiers
                      if not isinstance(name, InferredDimension)}
            for pair in source_pairs(claim):
                active.update(doc_catalog_names(pair))
            for item in claim.mapping_evidence:
                ref = item.get("proposed_table_ref")
                if ref and self.zone_b_catalog:
                    for table in self.zone_b_catalog.table_candidates(ref):
                        active.update(table.table_fqn.casefold().split("."))
                        active.update(c.casefold() for c in table.columns)
            return frozenset(disclosure_identifiers(
                active, (name for name in self.restricted_identifiers
                         if isinstance(name, InferredDimension)),
            ))

        def project_columns(claim, excerpts, resolver):
            if public := project_column_prose(
                claim.statement, excerpts, claim_restricted(claim),
                partial(_unique_field_label, resolver, require_pinned=True),
            ):
                self._public_rules[id(claim)] = public

        # Freeze disclosure restrictions before independently routed claims are checked.
        self._public_rules.clear()
        self._metadata_owners.clear()
        # A str subclass compares equal to an ordinary string. Defer tentative
        # names until all stronger candidate, declaration and catalog proofs exist.
        inferred_names = {s.casefold() for s in self.restricted_identifiers
                          if isinstance(s, InferredDimension)}
        self.restricted_identifiers.difference_update(inferred_names)
        owners = defaultdict(list)
        for candidate in candidates:
            # Keep physical dimension contributions on the variant. Route the
            # assertion separately so missing ownership or labels fail validation.
            grouping_peers = {
                id(p)
                for p in candidate.peers
                if grouping_field(p.statement, include_formula=True)
                or grouping_declaration(p.statement)
            }
            variants.difference_update(grouping_peers)
            candidate.peers[:] = [p for p in candidate.peers if id(p) not in grouping_peers]
            evidence = candidate.evidence
            methods = list(_method_metadata(candidate, self._mapping_lines))

            def physical(record, methods=methods):
                return (
                    record.table
                    or not record.field
                    or not any(
                        record.claim_fingerprint == key
                        and record.spans == (span,)
                        and record.field.casefold() == method
                        for key, span, method in methods
                    )
                )

            if methods:
                candidate.field_labels = tuple(filter(physical, candidate.field_labels))
            self.restricted_identifiers.update(
                candidate_identifiers(evidence, filter(physical, candidate.contributions))
            )
            if self.zone_b_catalog:
                for source in evidence.source_tables:
                    for table in self.zone_b_catalog.table_candidates(source):
                        self.restricted_identifiers.update(table.table_fqn.split("."))
                        self.restricted_identifiers.update(table.columns)
            for pair in source_pairs(candidate.claim):
                owners[pair].append(candidate)

        @cache
        def doc_catalog_names(pair) -> frozenset[str]:
            if not self.zone_b_catalog:
                return frozenset()
            lines = self._mapping_lines(pair)
            if not lines:
                return frozenset()
            found = set()
            for line in lines:
                for match in re.finditer(
                    r"(?<![\w.])([A-Za-z_]\w*(?:\.[A-Za-z_]\w*){1,2})(?![\w.])", line
                ):
                    ref = match[1]
                    for candidate_ref in (ref, ref.rsplit(".", 1)[0]):
                        if "." in candidate_ref:
                            for table in self.zone_b_catalog.table_candidates(candidate_ref):
                                found.update(table.table_fqn.casefold().split("."))
                                found.update(c.casefold() for c in table.columns)
                if _COLUMN_WORD.search(line):
                    found.update(catalog_names().intersection(_tokens(_identifier_forms(line))))
            return frozenset(found)

        formulas = defaultdict(list)
        attributions = {}
        dictionary_groups = {}
        group_subjects = defaultdict(set)
        dictionaries = {}
        declarations = set()
        term_owners = defaultdict(set)
        term_rows = {}
        documents = {}
        for claim in self.claims:
            rule = claim.statement
            dimension = _inferred_dimension(rule)
            if dimension:
                if dimension[1]:
                    self.restricted_identifiers.add(dimension[2].casefold())
                else:
                    inferred_names.add(dimension[2].casefold())
            if catalog_names():
                doc_active = set()
                for pair in source_pairs(claim):
                    doc_active.update(doc_catalog_names(pair))
                for item in claim.mapping_evidence:
                    ref = item.get("proposed_table_ref")
                    if ref:
                        for table in self.zone_b_catalog.table_candidates(ref):
                            doc_active.update(table.table_fqn.casefold().split("."))
                            doc_active.update(c.casefold() for c in table.columns)
                for value in rule.model_dump(exclude={"statement_type"}).values():
                    for text in value if isinstance(value, list) else (value,):
                        if not isinstance(text, str):
                            continue
                        tokens = _tokens(_identifier_forms(text))
                        if doc_active:
                            self.restricted_identifiers.update(doc_active.intersection(tokens))
                        if physical_prose_names(text, frozenset()):
                            # Keep catalog collisions visible to disclosure checks, but
                            # authenticate each occurrence before treating it as a column.
                            candidates_in_text = catalog_names().intersection(tokens)
                            physical = physical_prose_names(text, candidates_in_text)
                            self.restricted_identifiers.update(candidates_in_text & physical)
            identifiers = _declaration_identifiers(rule)
            if identifiers:
                declarations.add(id(claim))
                if dimension and not dimension[1]:
                    identifiers.discard(dimension[2].casefold())
                self.restricted_identifiers.update(identifiers)
            if self.zone_b_catalog and (reference := term_reference(claim)):
                declarations.add(id(claim))
                source = claim.sources[0]
                pair = source.anchor.get("doc_id"), source.anchor.get("version_id")
                lines = self._mapping_lines(pair)
                if (source.anchor.get("project_id") == self.zone_b_catalog.project_id
                        and (n := verified_claim_line(claim, source, lines))
                        and self._equivalent_excerpts(claim, claim_line=n) == [rule.assertion]):
                    if pair not in documents:
                        documents[pair] = lines, _heading_chains(lines)
                    chain = documents[pair][1][n]
                    if all(self._structural_line_allowed(rule, pair, h) for _, h, _ in chain):
                        term_owners[pair, n].add(
                            ((rule.target, rule.business_domain, rule.applicable_scope), chain)
                        )
                        term_rows[id(claim)] = reference, chain
            attribution = attributed_definition(rule)
            if (
                rule.statement_type == "definition" and not rule.formula
                and len(claim.sources) > 1
            ):
                if "|" not in rule.assertion and len(rule.assertion.splitlines()) == 1:
                    attribution = equivalent_definition(rule, self._equivalent_excerpts(claim))
                # Unverified text can require rejection, never establish provenance.
                if not attribution and (
                    _unsafe_attributed_text(rule.assertion)
                    or any(
                        has_physical_attribution(self._source_excerpt(source.anchor))
                        or has_physical_attribution(getattr(source, "text", None) or "")
                        for source in claim.sources
                    )
                ):
                    declarations.add(id(claim))
            if group := dictionary_group(rule):
                declarations.add(id(claim))
                self.restricted_identifiers.update(group[1])
                dictionary_groups[id(claim)] = group
                for span in claim.spans():
                    key = (span.doc_id, span.version_id), span.start_line
                    group_subjects[key].add(_dictionary_subject(rule))
                dictionaries[id(claim)] = {field: set() for field in group[1]}
                attribution = None
            elif not attribution and (members := dictionary_fields(rule)):
                declarations.add(id(claim))
                self.restricted_identifiers.update(members)
                dictionaries[id(claim)] = members
            if attribution:
                attributions[id(claim)] = attribution
                self.restricted_identifiers.update(attribution.reference.split("."))
            if claim.statement.statement_type == "formula":
                for pair in source_pairs(claim):
                    formulas[pair].append(claim)

        confirmed = catalog_names() | {s.casefold() for s in self.restricted_identifiers}
        self.restricted_identifiers.update(confirmed.intersection(inferred_names))
        self.restricted_identifiers.update(
            InferredDimension(name) for name in inferred_names - confirmed
        )
        resolvers = {}
        dictionary_labels = defaultdict(lambda: defaultdict(set))
        verified_rows = {}
        dictionary_separators = {}
        verified_groups = []
        table_targets = defaultdict(set)
        for claim in self.claims:
            members = dictionaries.get(id(claim))
            if not members or len(claim.sources) != 1 or has_explicit_mapping(claim):
                continue
            rule = claim.statement
            pairs = source_pairs(claim)
            if len(pairs) != 1 or _contains_provenance(rule) or _unsafe_branch(rule):
                continue
            pair = next(iter(pairs))
            lines = self._mapping_lines(pair)
            locations = list(verified_declaration_lines(
                claim, lines, self.document_lines.get(pair, {}), table_row=True,
            ))
            if len(locations) != 1 or not all(
                self._label_line_allowed(rule, pair, n) for n in locations[0]
            ):
                continue
            if group := dictionary_groups.get(id(claim)):
                allowed = partial(self._structural_line_allowed, rule, pair)
                if pair not in documents:
                    documents[pair] = lines, _heading_chains(lines)
                number = locations[0][0]
                chains = documents[pair][1]
                chain = chains[number]
                title = chain[0][2] if chain and chain[0][0] == 1 else None
                table_name = _table_title(title)
                catalog_verified = False
                if table_name:
                    table_targets[pair, chain[0]].add(_dictionary_subject(rule)[:2])
                    if not self.zone_b_catalog:
                        continue
                    table = self.zone_b_catalog.resolve_table(table_name)
                    if (isinstance(table, AdmissionBlocker)
                            or claim.sources[0].anchor.get("project_id") != table.project_id):
                        continue
                    self.restricted_identifiers.update(table.table_fqn.split("."))
                    self.restricted_identifiers.update(table.columns)
                    if not group[1] <= {c.casefold() for c in table.columns}:
                        continue
                    catalog_verified = True
                if len(group_subjects[pair, number]) != 1 or not _dictionary_scope(
                    rule, chains, number, allowed, formulas[pair], table_name
                ):
                    continue
                scope = _dictionary_public_scope(rule, table_name, chain)
                if not scope:
                    continue
                if pair not in dictionary_separators:
                    dictionary_separators[pair] = dictionary_row_separators(
                        lines, partial(self._frozen_line, pair)
                    )
                if public := project_dictionary_group(
                    rule, group, lines, dictionary_separators[pair].get(number), allowed,
                    catalog_verified=catalog_verified,
                    restricted_folded=restricted_folded() if catalog_verified else frozenset(),
                ):
                    public = public.model_copy(update={"applicable_scope": scope})
                    if table_name:
                        verified_groups.append((id(claim), public, (pair, chain[0])))
                    else:
                        self._public_rules[id(claim)] = public
                continue
            labels = dictionary_labels[dictionary_context(claim, pair)]
            for column, names in members.items():
                labels[column].update(names)
            verified_rows[id(claim)] = labels
        for claim_id, public, root in verified_groups:
            if len(table_targets[root]) == 1:
                self._public_rules[claim_id] = public
        restricted_folded.cache_clear()
        required_projections = set()
        for claim in self.claims:
            rule = claim.statement
            prose_names = set()
            if (isinstance(rule, Rule) and not rule.formula
                    and rule.statement_type in ("definition", "boundary", "exception", "filter")
                    and (rule.statement_type != "filter" or id(claim) not in variants)
                    and id(claim) not in declarations
                    and "|" not in rule.assertion):
                prose_names = {
                    token for text in (rule.assertion, *rule.conditions, *rule.exceptions)
                    for token in physical_prose_names(text, claim_restricted(claim))
                }
                if prose_names:
                    declarations.add(id(claim))
                    if rule.statement_type in ("boundary", "exception", "filter"):
                        required_projections.add(id(claim))
            if (id(claim) in variants and id(claim) not in required_projections
                    or _contains_provenance(rule)):
                continue
            if _unsafe_branch(rule):
                declarations.add(id(claim))
                continue
            if id(claim) in dictionaries:
                if id(claim) in verified_rows and (public := project_dictionary(
                    rule, dictionaries[id(claim)], verified_rows[id(claim)],
                    self.restricted_identifiers,
                )) and not _contains_provenance(public):
                    self._public_rules[id(claim)] = public
                continue
            if id(claim) in term_rows:
                reference, chain = term_rows[id(claim)]
                pair = next(iter(source_pairs(claim)))
                lines = self._mapping_lines(pair)
                name = reference.rsplit(".", 1)[1].casefold()
                source = self._corroborated_table(rule, pair, lines, {name}, term_owners, chain)
                if source:
                    resolver = PublicFieldResolver(
                        None, (), {}, lines, restricted_folded(), self.zone_b_catalog,
                        standalone=(claim, source),
                    )
                    label = _unique_field_label(resolver, reference, require_pinned=True)
                    if label:
                        self._public_rules[id(claim)] = rule.model_copy(
                            update={"assertion": f"{rule.target}：{label}"},
                        )
                continue
            observation = None
            heading_only = _distribution_candidate(claim, self._mapping_lines)
            inferred = _inferred_dimension(rule)
            if rule.statement_type in ("definition", "filter", "boundary"):
                observation = _OBSERVATION.fullmatch(rule.assertion.strip())
            metadata = observation is not None or heading_only or inferred is not None
            if metadata:
                declarations.add(id(claim))
                cells = [
                    cell.strip().strip("`") for cell in rule.assertion.strip().strip("|").split("|")
                ]
                if (
                    rule.formula
                    or rule.exceptions
                    or rule.effective_from or rule.effective_to or rule.precision != "不适用"
                    or structured_evidence(claim)
                    or len(claim.sources) != 1
                    or (
                        rule.conditions
                        and not heading_only
                        and (not observation or rule.conditions != cells)
                    )
                ):
                    continue
            combined = None
            if (not metadata and not prose_names and rule.statement_type == "filter"
                    and id(claim) in declarations):
                combined = _combined_filter(rule)
                if not combined:
                    continue
            role = combined[0] if combined else structural_field(rule)
            declaration = grouping_declaration(rule)
            pinned_group = declaration is not None
            if declaration:
                declarations.add(id(claim))
                if not self.zone_b_catalog:
                    continue
            field = role or (declaration.field if declaration else grouping_field(rule))
            if field and not role and (rule.exceptions or (declaration and rule.conditions)):
                declarations.add(id(claim))
                continue
            attribution = attributions.get(id(claim))
            column_prose = not (field or attribution or metadata)
            if column_prose and (
                not prose_names or len(claim.sources) != 1 or not self.zone_b_catalog
            ):
                continue
            if attribution and "|" not in rule.assertion:
                self._project_attribution(claim, attribution)
                continue
            if field:
                self.restricted_identifiers.discard(field)
                self.restricted_identifiers.add(field)
            pairs = source_pairs(claim)
            if len(pairs) != 1:
                continue
            pair = next(iter(pairs))
            if pair not in documents:
                lines = self.document_texts.get(pair, "").splitlines()
                documents[pair] = lines, _heading_chains(lines)
            lines, chains = documents[pair]
            document_lines = self.document_lines.get(pair, {})
            excerpts = ()
            if column_prose:
                source = claim.sources[0]
                number = source.anchor["start_line"]
                if number != source.anchor["end_line"]:
                    number = verified_claim_line(claim, source, lines)
                    if not number:
                        continue
                excerpts = self._equivalent_excerpts(claim, claim_line=number)
                if not excerpts or _inside_fence(lines, number):
                    continue
            locations = set(
                [(number,)] if column_prose else
                _private_lines(
                    claim, lines, document_lines, heading_only, self.restricted_identifiers
                )
                if heading_only or inferred
                else _complete_filter_locations(claim, lines, document_lines)
                if combined
                else verified_declaration_lines(
                    claim,
                    lines,
                    document_lines,
                    table_row=bool(attribution),
                    grouping=field if not role else None,
                )
            )
            if len(locations) != 1:
                continue
            numbers = locations.pop()
            if declaration and (declaration.needs_header or declaration.mode == "explained"):
                if not capability_header(
                    lines, numbers[-1], partial(self._structural_line_allowed, rule, pair),
                    explained=declaration.mode == "explained",
                ):
                    continue
            if not all(self._label_line_allowed(rule, pair, n) for n in numbers):
                continue
            if attribution:
                self._project_attribution(claim, attribution)
                continue
            if has_explicit_mapping(claim):
                continue
            allowed = partial(
                self._structural_line_allowed if role or inferred else self._label_line_allowed,
                rule, pair,
            )
            heading = None
            observed_fields = set()
            chain = chains[numbers[-1]]
            rooted = bool(chain and chain[0][0] == 1)
            if inferred:
                if not rooted:
                    continue
                if rule.statement_type == "boundary" and (
                    rule.object.strip("`") != inferred[2]
                    or rule.applicable_scope != "维度可拆解性"
                    or not capability_header(lines, numbers[-1], allowed)
                    or not _consistent_grouping_table(
                        lines, numbers[-1], inferred[2].casefold(), inferred[0],
                    )
                    or _inside_fence(lines, numbers[-1])
                ):
                    continue
            elif heading_only and rule.statement_type == "boundary" and rooted and len(chain) > 1:
                # The boundary is complete on this line. Never inspect adjacent rows
                # to prove it, even when no table rows survived verification.
                heading = numbers[-1]
                if chain[-1][1] != heading:
                    continue
            elif metadata:
                if heading_only and (
                    rule.conditions or lines[numbers[-1] - 1].strip() != rule.assertion.strip()
                ):
                    continue
                section = _distribution_section(
                    lines, chains, numbers[-1], allowed, self.restricted_identifiers
                )
                if not section:
                    continue
                heading, observed_fields = section
                if heading_only and heading != numbers[-1]:
                    continue
            if field and not role and not formulas[pair] and len(claim.sources) == 1:
                if declaration:
                    continue
                labels = dictionary_labels[dictionary_context(claim, pair)]
                label = unique_dictionary_label(labels, field, self.restricted_identifiers)
                if label:
                    self._public_rules[id(claim)] = project_grouping(rule, field, label)
                continue
            if column_prose and not formulas[pair]:
                # Without a metric owner, each name must independently identify the same table.
                tables = [
                    table for table in self.zone_b_catalog.tables
                    if any(name.casefold() in prose_names for name in table.columns)
                ]
                if not tables or any(
                    not self._structural_line_allowed(rule, pair, n) for _, n, _ in chain
                ):
                    continue
                source = tables[0].table_fqn if len(tables) == 1 else self._corroborated_table(
                    rule, pair, lines, prose_names, term_owners, chain,
                )
                if not source:
                    continue
                resolver = PublicFieldResolver(
                    None, (), {}, lines, restricted_folded(), self.zone_b_catalog,
                    standalone=(claim, source),
                )
                project_columns(claim, excerpts, resolver)
                continue
            matches = []
            for candidate in owners[pair]:
                owner = candidate.claim.statement
                if (
                    source_pairs(candidate.claim) == pairs
                    and {s.anchor.get("project_id") for s in claim.sources}
                    == {s.anchor.get("project_id") for s in candidate.claim.sources}
                    and owner.business_domain == rule.business_domain
                    and rule.target.casefold() == owner.target.casefold()
                    and _section_scope(
                        rule, candidate, lines, numbers[-1], formulas[pair], chains,
                        allowed, heading=heading,
                    )
                    and overlaps(
                        rule.effective_from,
                        rule.effective_to,
                        owner.effective_from,
                        owner.effective_to,
                    )
                ):
                    matches.append(candidate)
            if len(matches) != 1:
                continue
            candidate = matches[0]
            if id(candidate) not in resolvers:
                resolver = resolvers[id(candidate)] = self._field_resolver(candidate)
                for fact in candidate.filter_facts:
                    if fact.predicate:
                        resolver.resolve(fact.field_name)
            resolver = resolvers[id(candidate)]
            if column_prose:
                if not candidate.ambiguous:
                    project_columns(claim, excerpts, resolver)
                continue
            if metadata:
                table = resolver.pinned_table()
                if (
                    not table or candidate.ambiguous or structured_evidence(candidate.claim) is None
                    or claim.sources[0].anchor.get("project_id") != table.project_id
                    or claim.mapping_evidence
                    or any(
                        sum(c.casefold() == name for c in table.columns) != 1
                        for name in observed_fields
                    )
                ):
                    continue
                if inferred or heading_only:
                    row = VariantRow(
                        numbers[-1],
                        [lines[n - 1].strip() for n in numbers] if inferred
                        else rule.assertion.splitlines(),
                        notes=list(rule.conditions),
                        filter_kind="exploratory",
                    )
                    candidate.rows.append((row, list(claim.spans()), claim))
                elif observation:
                    # Cell copies in a filter claim are private observations. Do not add
                    # a filter fact or credit the row towards mandatory coverage.
                    row = VariantRow(
                        numbers[-1], cells, predicate=cells[1], notes=[cells[0], *cells[2:]],
                        filter_kind="exploratory",
                    )
                    candidate.rows.append((row, list(claim.spans()), claim))
                candidate.peers.append(claim)
                variants.add(id(claim))
                continue
            if role:
                # A private dependency needs column proof, never a guessed public label.
                table = resolver.pinned_table()
                count = sum(1 for c in table.columns if c.casefold() == field) if table else 0
                temporal = ("时间语义", "日期语义", "time semantics", "temporal semantics")
                if (
                    count == 1
                    and rule.object.casefold() == candidate.claim.statement.object.casefold()
                    and ((chain and chain[-1][2].casefold() in temporal)
                         or (len(numbers) == 2 and lines[numbers[0] - 1].strip() == "时间语义"))
                    and any(
                        re.match(r"(?:依赖字段|dependency field)\s*[:：]",
                                 _BULLET.sub("", lines[n - 1].strip()), re.I)
                        for n in numbers
                    )
                ):
                    candidate.temporal_dependencies.add(field)
                if combined:
                    public = combined[1]
                    values = (public.assertion, *public.conditions, *public.exceptions)
                    grounded = {
                        part
                        for line in public.assertion.splitlines()
                        for part in (
                            line.strip(),
                            *(
                                [re.split(r"[:：]", line, maxsplit=1)[1].strip()]
                                if re.search(r"[:：]", line)
                                else []
                            ),
                        )
                        if part
                    }
                    if any(value.strip() not in grounded for value in values[1:]):
                        continue
                    if count != 1 or any(
                        _SQL_COMMENT.search(value)
                        or _unsafe_attributed_text(value)
                        or _restricted(value, self.restricted_identifiers)
                        for value in values
                    ):
                        continue
                    if _business_compatible(
                        public,
                        restricted=self.restricted_identifiers,
                        source_text=self._source_excerpts(claim),
                    ):
                        self._public_rules[id(claim)] = public
                        candidate.external_restrictions.append(claim)
                    continue
                if count > 1:
                    continue
                if count == 1 or any(
                    fact.field_name.split(".")[-1].strip('"`').casefold() == field
                    for fact in candidate.filter_facts
                    if fact.predicate
                ):
                    candidate.peers.append(claim)
                    variants.add(id(claim))
                continue
            label = _unique_field_label(resolver, field, require_pinned=pinned_group)
            if label and (public := _project_capability(rule, declaration, label, field)):
                self._public_rules[id(claim)] = public

        # Field resolution may have added restrictions since dictionary projection.
        restricted_folded.cache_clear()
        by_source = defaultdict(list)
        for claim in self.claims:
            for source in claim.sources:
                if fingerprint := getattr(source, "fingerprint", None):
                    by_source[fingerprint].append(claim)
        for claim in self.claims:
            if (id(claim) not in declarations and id(claim) not in attributions
                    and id(claim) not in self._public_rules and isinstance(claim.statement, Rule)):
                self._project_metadata_paths(claim, restricted_folded, by_source)
        # A routed restriction still needs its own public projection.
        variants.difference_update(required_projections - self._public_rules.keys())
        return (declarations | attributions.keys()) - variants - self._public_rules.keys()

    def _field_resolver(self, candidate):
        rule = candidate.claim.statement
        pairs = source_pairs(candidate.claim)
        doc_text = ""
        names = {}
        all_labels = candidate.field_labels
        if len(pairs) == 1:
            pair = next(iter(pairs))
            lines = self.document_texts.get(pair, "").splitlines()
            doc_text = "\n".join(
                line if self._label_line_allowed(rule, pair, number) else ""
                for number, line in enumerate(lines, 1)
            )
            names = public_field_names(doc_text)
            all_labels = tuple(
                item
                for item in all_labels
                if all(self._label_line_allowed(rule, pair, s.start_line) for s in item.spans)
            )
            explicit = [
                c
                for c in self.claims
                if source_pairs(c) == pairs
                and has_explicit_mapping(c)
                and c.statement.business_domain == rule.business_domain
                and _norm_scope(c.statement.applicable_scope)
                in (_norm_scope(rule.applicable_scope), "全部", "不适用")
                and overlaps(
                    getattr(c.statement, "effective_from", None),
                    getattr(c.statement, "effective_to", None),
                    rule.effective_from,
                    rule.effective_to,
                )
            ]
            # A label can prove a field name without transferring ownership of its claim.
            all_labels = (
                *all_labels,
                *verified_field_labels(
                    explicit,
                    document_text=doc_text,
                    document_lines=self.document_lines.get(pair, {}),
                    restricted_identifiers=self.restricted_identifiers,
                ),
            )
        return PublicFieldResolver(
            candidate,
            all_labels,
            names,
            doc_text.splitlines(),
            self.restricted_identifiers,
            self.zone_b_catalog,
        )

    def _case_subjects(self, candidate, rule):
        if not rule.formula or not (rule.conditions or rule.exceptions):
            return frozenset(), False
        branch = _formula_branch(unwrap_markdown_sql(rule.formula))
        if not branch:
            return frozenset(), False
        columns = {c.sql(dialect="doris"): c for c in branch[1].find_all(exp.Column)}
        if len(columns) != 1:
            return frozenset(), False
        reference, predicate_column = columns.popitem()
        resolver = self._field_resolver(candidate)

        def pinned_name(column):
            qualifier = ".".join(part.name for part in column.parts[:-1])
            table = resolver.pinned_table(qualifier)
            name = column.name
            if table and sum(c.casefold() == name.casefold() for c in table.columns) == 1:
                return name
            return None

        if not (name := pinned_name(predicate_column)):
            return frozenset(), False
        label = _unique_field_label(resolver, reference, require_pinned=True)
        # A THEN column must never become an alternative predicate label.
        operand = branch[-1].args["ifs"][0].args["true"]
        pinned_pair = isinstance(operand, exp.Column) and bool(pinned_name(operand))
        return frozenset({name, label} if label else {name}), pinned_pair

    def _formula_projection(self, candidate, claim, *, admitted=False):
        rule = claim.statement
        subjects, pinned_pair = self._case_subjects(candidate, rule)
        public = _public_formula_annotations(
            rule, admitted=admitted, allowed_subjects=subjects, pinned_pair=pinned_pair,
        )
        if public is None:
            return None
        # Pending emission may see a changed rule, even one with no annotations.
        sql = unwrap_markdown_sql(rule.formula or "")
        case_formula = bool(_branch_fragment(sql))
        key = semantic_fingerprint(rule)
        if not claim.sources:
            return None
        for source in claim.sources:
            # Legacy coordinate-only claims carry no frozen evidence to revalidate.
            sliced = any(source.anchor.get(k) is not None for k in ("start_offset", "end_offset"))
            if public is rule and not sliced and not (
                hasattr(source, "fingerprint") or hasattr(source, "rules")
            ):
                continue
            pair = source.anchor.get("doc_id"), source.anchor.get("version_id")
            lines = self._mapping_lines(pair)
            excerpt = _original(source, lines)
            if not excerpt or getattr(source, "status", None) not in (None, "MERGED"):
                return None
            if not all(
                self._label_line_allowed(rule, pair, n)
                for n in range(source.anchor["start_line"], source.anchor["end_line"] + 1)
            ) or not any(
                link.get("fingerprint") == key and link.get("status", "MERGED") == "MERGED"
                for link in getattr(source, "rules", ())
            ):
                return None
            if case_formula or sliced:
                # Offsets authenticate the excerpt, but ownership needs the surrounding lines.
                first, last = source.anchor["start_line"], source.anchor["end_line"]
                full = "\n".join(lines[first - 1 : last])
                if sliced and unwrap_markdown_sql(excerpt) != unwrap_markdown_sql(full):
                    return None
                if case_formula:
                    if "\n" not in full.strip():
                        if unwrap_markdown_sql(full) != sql and not equivalent_formula_surfaces(
                            rule, rule.model_copy(update={"assertion": full})
                        ):
                            return None
                    elif not any(
                        unwrap_markdown_sql(row) == sql
                        or equivalent_formula_surfaces(
                            rule, rule.model_copy(update={"assertion": row})
                        )
                        for row in lines[first - 1 : last]
                        if row.strip()
                    ):
                        return None
        return public

    def _mount_unbound_variant(self, candidate, ref, filters, blockers, decision):
        rule = candidate.claim.statement
        evidence = candidate.evidence
        formula_claims = [candidate.claim, *candidate.corroborating, *candidate.metadata]
        group = candidate.claims
        identity = rule.model_copy(update={"display_label": None})
        if not evidence.source_tables and rule.formula == rule.assertion:
            lhs, rhs = split_top_level_assignment(rule.formula)
            if lhs == rule.target:
                canonical = f"{lhs} = {rhs}"
                identity = identity.model_copy(
                    update={"formula": canonical, "assertion": canonical}
                )
        substantive_notes = sorted(
            {
                note.strip().strip("`")
                for row, _, _ in candidate.rows
                if row.filter_kind in ("required", "note_only")
                for note in row.notes
                if is_substantive_note_condition(note)
            }
        )
        unrecoverable_notes = sorted(
            {
                _BULLET.sub("", cell.strip()).strip().strip("`")
                for row, _, _ in candidate.rows
                if row.unrecoverable
                for cell in row.cells
                if cell.strip() not in ("", "—", "-")
            }
        )
        definition = dict(
            formula_fingerprint=semantic_fingerprint(identity),
            formula=evidence.formula,
            filters=sorted(filters),
            sources=sorted(evidence.source_tables),
            grain=evidence.grain_columns,
            raw_filters=evidence.filter_predicates,
            **({"substantive_notes": substantive_notes} if substantive_notes else {}),
            **({"unrecoverable_notes": unrecoverable_notes} if unrecoverable_notes else {}),
        )
        topic_path = f"knowledge/{_domain(rule.business_domain)}/t{digest(ref, definition)[:20]}.md"
        reason = (
            _GRAIN_PENDING_REASON
            if any(b.location == "grain" for b in blockers)
            else "固定快照缺少来源表，待补充绑定后方可取数。"
            if any(b.code == "TABLE_NOT_FOUND" for b in blockers)
            else _UNBOUND_PENDING_REASON
        )
        labels = {
            "condition": "强制条件",
            "exception": "业务例外",
            "effective_from": "生效日期",
            "effective_to": "截止日期",
            "precision": "计算精度",
            "unrecoverable_filter": "固定筛选",
        }
        missing = list(dict.fromkeys(labels[o.kind] for o in decision.uncovered_obligations))
        if missing:
            reason = (
                (reason if blockers else "")
                + "尚未编译以下业务约束，完成等价核验前不可取数。"
                + "、".join(missing)
                + "。"
            )
        elif any(code.endswith("_UNSUPPORTED") for code in decision.reason_codes):
            reason = "当前无法编译该计算公式，完成等价核验前不可取数。"
        # Describe only simple aggregates whose operation is explicit. Never expose
        # operands or infer a calculation from a nested SQL expression.
        aggregate = re.fullmatch(
            r"(SUM|COUNT|AVG|MAX|MIN)\s*\(\s*([a-z_][\w.]*|\*)\s*\)",
            evidence.formula.strip(),
            re.I | re.ASCII,
        )
        formula = _UNBOUND_BUSINESS_FORMULA
        if aggregate and (aggregate[2] != "*" or aggregate[1].upper() == "COUNT"):
            operation = {
                "SUM": "对非空值求和",
                "COUNT": "统计非空值的数量",
                "AVG": "计算非空值的平均值",
                "MIN": "取非空值的最小值",
                "MAX": "取非空值的最大值",
            }[aggregate[1].upper()]
            if aggregate[2] == "*":
                operation = "统计记录数"
            formula = f"在适用范围内{operation}。"
        entry = dict(
            ref=ref,
            display_name=_public_name(rule),
            business_formula=formula,
            pending_reason=reason,
            depends_on_metrics=[],
        )

        restricted = self.restricted_identifiers
        facts = candidate.filter_facts

        def public_detail(text, *, resolved_label=False):
            if text and _branch_fragment(text):
                raise VariantConflict(_RESTRICTIONS.code, _RESTRICTIONS.message, "restrictions")
            return (
                text
                and not text.startswith(("#", "详见", "参见", "请参阅", "具体计算依据见"))
                and not re.search(
                    r"固定快照|关联专题|审批状态|验证状态|待审批|审批通过|已核验", text
                )
                and not _contains_restricted_or_sensitive(text, restricted)
                # Resolved labels already passed the narrower field grammar and
                # contextual SQL checks. Free-form prose still needs the full audit.
                and (resolved_label or not unsafe_public_text(text))
                and not any(c in text for c in "\r\n<>")
            )

        def project_detail(value, source_text):
            text = _project(value, source_text, restricted)
            if text is None:
                raise VariantConflict("PUBLIC_TEXT_UNSAFE", _RESTRICTIONS.message, "restrictions")
            return text

        assertion = _metric_description(rule, self._source_excerpts(candidate.claim), restricted)
        if assertion is None:
            raise VariantConflict("PUBLIC_TEXT_UNSAFE", _RESTRICTIONS.message, "restrictions")
        if public_detail(assertion):
            try:
                PendingMetric.model_validate(dict(entry, business_formula=assertion))
                check_scalars(assertion)
            except (Invalid, ValidationError):
                pass
            else:
                entry["business_formula"] = assertion
        scope_candidates = [_scope(rule)]
        if rule.grain != "不适用":
            scope_candidates.append(_scope(rule.model_copy(update={"grain": "不适用"})))
        for candidate_scope in scope_candidates:
            if _branch_fragment(candidate_scope):
                raise VariantConflict(_RESTRICTIONS.code, _RESTRICTIONS.message, "restrictions")
            if _contains_restricted_or_sensitive(candidate_scope, restricted):
                continue
            try:
                check_scalars(candidate_scope)
                _check_business_text("scope", candidate_scope)
            except Invalid:
                continue
            entry["scope"] = candidate_scope
            break
        # The unit is a verified business attribute. A token shared with a physical
        # identifier elsewhere must not erase it. Keep scalar and source-path checks.
        if rule.unit and rule.unit != "不适用":
            try:
                check_scalars(rule.unit)
                _check_business_text("unit", rule.unit)
            except Invalid:
                pass
            else:
                entry["unit"] = rule.unit
        paragraphs = {}
        spans = defaultdict(list)
        roles = {id(c): "binding" for c in candidate.peers}
        roles.update({id(c): "formula" for c in formula_claims})
        if not any(s for c in formula_claims for s in c.spans()):
            raise VariantConflict("EVIDENCE_MISSING", "缺少已核实的原文依据", "formula")

        def supplement(label, value, origins, claim=None):
            raw = value.strip().strip("`").rstrip("。")
            if not origins or (
                "](" not in raw
                and not _BAD_PUBLIC_SYNTAX.search(unquote(unicodedata.normalize("NFKC", raw)))
                and (
                    not any(ch.isalnum() for ch in raw)
                    or not is_substantive_note_condition(raw)
                    or raw
                    in {
                        "补充",
                        "固定",
                        "待绑定",
                        rule.applicable_scope,
                        rule.precision,
                        rule.grain,
                    }
                    or raw == entry["business_formula"].rstrip("。")
                )
            ):
                return
            excerpts = (
                self._source_excerpts(claim)
                if claim is not None
                else tuple(self._source_excerpt(span.model_dump()) for span in origins)
            )
            value = project_detail(value, excerpts)
            text = value.strip().strip("`").rstrip("。")
            if (
                not origins
                or not public_detail(text)
                or not is_substantive_note_condition(text)
                or text
                in {"补充", "固定", "待绑定", rule.applicable_scope, rule.precision, rule.grain}
                or text == entry["business_formula"].rstrip("。")
            ):
                return
            key = (label, _inherited_time(text) or text)
            paragraphs.setdefault(key, f"{label}为{text}。")
            spans[key].extend(origins)

        for claim in candidate.external_restrictions:
            if public := self._public_rules.get(id(claim)):
                for line in public.assertion.splitlines():
                    label = "业务例外" if line in public.exceptions else "适用条件"
                    supplement(label, line, list(claim.spans()), claim)
        for claim in candidate.restrictions:
            label = "业务例外" if claim.statement.statement_type == "exception" else "适用条件"
            roles[id(claim)] = claim.statement.statement_type
            text = claim.statement.assertion
            for line in text.splitlines() if _inheritance_lines(text) else (text,):
                supplement(label, line, list(claim.spans()), claim)
        for claim in group:
            statement = self._public_rules.get(id(claim), claim.statement)
            if not isinstance(statement, Rule):
                continue
            if claim.statement.assertion in candidate.unresolved_exclusions:
                roles[id(claim)] = "exception"
                supplement("业务例外", statement.assertion, list(claim.spans()), claim)
            if statement.statement_type == "formula":
                statement = self._formula_projection(candidate, claim)
                if statement is None:
                    raise VariantConflict(_RESTRICTIONS.code, _RESTRICTIONS.message, "restrictions")
            for condition in statement.conditions:
                if self._repeated_inheritance(claim, condition):
                    continue
                if any(
                    owner is claim and condition.strip().strip("`") in (
                        row.predicate, *row.projected_notes
                    )
                    for row, _, owner in candidate.rows
                ):
                    continue
                supplement("适用条件", condition, list(claim.spans()), claim)
            for exception in statement.exceptions:
                supplement("业务例外", exception, list(claim.spans()), claim)
        rows = []
        for row, origins, peer in candidate.rows:
            role = (
                "binding"
                if row.unrecoverable
                else "dimension"
                if row.dimension
                else row.filter_kind
            )
            rows.append(dict(kind=role, cells=row.cells, spans=[s.model_dump() for s in origins]))
            if peer:
                roles[id(peer)] = role
            if row.unrecoverable and not row.notes:
                for note in row.cells:
                    text = _BULLET.sub("", note.strip()).strip().strip("`")
                    supplement("适用条件", text, origins, peer)
        resolver = self._field_resolver(candidate)
        filter_facts = []
        for fact in facts:
            fact = self._public_note_fact(candidate, fact)
            if fact.predicate:
                label = resolver.resolve(fact.field_name, legacy_fallback=True)
                if not public_detail(label, resolved_label=True):
                    raise VariantConflict(
                        "FILTER_FIELD_UNPROVEN",
                        "筛选条件缺少可公开的业务字段名称，请补充确认",
                        "filter",
                    )
                fact = fact.model_copy(update={"public_field": label})
            filter_facts.append(fact)
            text = public_filter_text(fact)
            if not text or _contains_restricted_or_sensitive(text, restricted):
                raise VariantConflict(
                    "FILTER_UNCOVERED", f"筛选事实 {fact.fact_id[:10]} 无法安全表述", "filter"
                )
            if fact.spans and fact.needs_prose:
                paragraphs[fact.fact_id] = text
                spans[fact.fact_id].extend(fact.spans)
            else:
                entry["business_formula"] += "\n" + text
        topic = None
        if spans:
            try:
                topic = parse_topic(
                    topic_path,
                    f"# {_public_name(rule)}\n\n" + "\n\n".join(paragraphs.values()) + "\n",
                )
            except Invalid as exc:
                raise VariantConflict("PUBLIC_TEXT_UNSAFE", "专题内容不安全", "knowledge") from exc
            entry["knowledge_refs"] = [dict(ref=topic["ref"], purpose="explanation")]
        try:
            if not _public_label_ok(
                entry["display_name"], self.restricted_identifiers, enforce_restricted=True
            ) or (
                validate_public_content(
                    [
                        entry.get(k)
                        for k in (
                            "display_name",
                            "business_formula",
                            "pending_reason",
                            "scope",
                            "unit",
                        )
                    ],
                    restricted_identifiers=self.restricted_identifiers,
                )
            ):
                raise VariantConflict(
                    "PENDING_REJECTED", "待绑定指标包含受限内容", "pending_metrics"
                )
            validated = PendingMetric.model_validate(entry)
            check_scalars(entry)
            for key, value in validated.model_dump(exclude_none=True).items():
                _check_business_text(key, json.dumps(value, ensure_ascii=False))
        except (Invalid, ValidationError) as exc:
            raise VariantConflict("PENDING_REJECTED", str(exc), "pending_metrics") from exc
        if ref in self.sql_variant_refs or (
            ref in self.assets and self.assets[ref].kind != "pending_metric"
        ):
            raise VariantConflict("METRIC_CONFLICT", "指标标识已占用", "metrics")
        owner = self._ensure_unbound_owner(rule)
        pending = _extension(owner).setdefault("pending_metrics", [])
        def _pending_key(item):
            normalized = deepcopy({k: v for k, v in item.items() if k != "display_name"})
            _strip_background_refs(normalized)
            return normalized

        existing = next((item for item in pending if item["ref"] == ref), None)
        existing_same = existing is not None and (
            existing == entry
            or (
                (ref in self.assets or ref in self.unbound_variant_refs)
                and _pending_key(existing) == _pending_key(entry)
            )
        )
        if ref in self.unbound_variant_refs and any(
            c.ref == ref and c.unbound_evidence.get("definition") != definition for c in self.claims
        ):
            existing_same = False
        if (existing is not None and not existing_same) or (ref in self.assets and not existing):
            raise VariantConflict(
                "METRIC_CONFLICT", "同一业务变体待绑定定义不一致", "pending_metrics"
            )
        if topic:
            topic = self._variant_topic(topic_path, topic, existing_same, required=bool(existing))
            if topic_path not in self.before:
                self.docs[topic_path] = topic
            for origins, section in zip(spans.values(), topic["sections"], strict=True):
                unique = {tuple(s.model_dump().values()): s for s in origins}
                self._bind_variant(topic, section, unique)
        if not existing:
            pending.append(entry)
        for claim in group:
            claim.delivered_facts = [
                f.model_copy(update={"knowledge_ref": topic["ref"]})
                if f.spans and f.needs_prose and topic
                else f
                for f in filter_facts
            ]
            claim.unbound_evidence = dict(
                definition=definition, rows=rows, role=roles[id(claim)], signed_rows=True
            )
            claim.paragraph = claim.paragraph_sha256 = ""
            if topic:
                for origins, section in zip(spans.values(), topic["sections"], strict=True):
                    if all(span in origins for span in claim.spans()):
                        claim.paragraph = topic["ref"] + "#" + section["section_anchor"]
                        claim.paragraph_sha256 = section["content_sha256"]
                        break
            claim.route(
                "reuse" if ref in self.assets else "pending_metrics",
                ref,
                reason,
            )
        self.unbound_variant_refs.add(ref)
        self.variant_domains[ref] = rule.business_domain

    def _review_variant(self, group, evidence, blockers):
        ref = self._variant_ref(evidence.domain, evidence.metric_name, evidence.filter_predicates)
        self._block_claims(group, ref, blockers)

    def _block_claims(self, group, ref, blockers):
        diagnostics = [
            dict(
                code=b.code,
                location=b.location,
                target_ref=ref,
                message=b.message
                if b.code
                in {
                    "FILTER_CONDITION_MISSING",
                    "FILTER_UNCOVERED",
                    "FILTER_FIELD_UNPROVEN",
                    "FILTER_MANDATORY_UNPROVEN",
                    "FILTER_EVIDENCE_MISMATCH",
                }
                else _SAFE_MESSAGES.get(b.code, "SQL 变体未通过物理或语义校验，请核实依据后重建"),
            )
            for b in blockers
        ]
        self.review_blockers.extend(diagnostics)
        self.blocked_targets.update(c.statement.target for c in group)
        first = diagnostics[0]
        for c in group:
            c.route(
                "review_blocker", "", f"[{first['code']}] {first['message']}", code=first["code"]
            )
            for i, diagnostic in enumerate(diagnostics[1:], 1):
                code = diagnostic["code"]
                key = f"{code}:{i}" if code in c.diagnostics else code
                c.diagnostics[key] = f"[{code}] {diagnostic['message']}"

    def _public_note_fact(self, candidate, fact):
        if fact.kind != "note_only" or fact.predicate:
            return fact
        for row, spans, owner in candidate.rows:
            if (owner and tuple(spans) == fact.spans and row.filter_kind == "note_only"
                    and (public := self._public_rules.get(id(owner)))
                    and owner.statement.statement_type == "boundary"
                    and fact.notes == (owner.statement.assertion,)):
                return fact.model_copy(update={
                    "notes": (public.assertion,), "substantive_notes": (public.assertion,),
                })
        return fact

    def _mount_variant(self, candidate, admitted, filter_facts):
        group = candidate.claims
        resolver = self._field_resolver(candidate)
        path, model, dataset = variant_dataset(self.docs, self.before, admitted)
        dimensions = supported_dimensions(
            self.assets, model["name"], dataset["name"], admitted.proven_dimensions
        )
        aliases = admitted.logical_fields | admitted.partition_fields
        facts = []
        for fact in filter_facts:
            fact = self._public_note_fact(candidate, fact)
            field = fact.field_name.split(".")[-1].strip('"`')
            logical_name = aliases.get(field.casefold())
            # Keep original casing only for an admitted identity alias. Renamed fields
            # must use their logical alias even if the source spelling was not redacted.
            identity = logical_name and logical_name.casefold() == field.casefold()
            fact = project_fact(
                fact, self._input_restrictions if identity else self.restricted_identifiers
            )
            if (
                fact.needs_prose
                and fact.predicate
                and (
                    label := resolver.resolve(
                        fact.field_name, allow_partition_fallback=fact.public_field == "该字段"
                    )
                )
            ):
                fact = fact.model_copy(update={"public_field": label})
            elif (
                logical_name
                and fact.public_field == "该字段"
                and not _restricted(logical_name, self._input_restrictions)
            ):
                fact = fact.model_copy(update={"public_field": logical_name})
            if fact.executable or fact.operator:
                try:
                    if not fact.executable:
                        table = self.zone_b_catalog.resolve_table(admitted.source_table_fqn)
                        if isinstance(table, AdmissionBlocker):
                            raise ValueError("missing snapshot table")
                        table.check_filter_field(fact.field_name)
                    logical = (
                        rewrite_filter(fact.predicate, aliases)
                        if fact.executable or logical_name
                        else fact.predicate
                    )
                except ValueError as exc:
                    raise VariantConflict("FILTER_REJECTED", "无法核实筛选条件", "filter") from exc
                fact = fact.model_copy(update={"logical_predicate": logical})
            if fact.needs_prose and (
                not public_filter_text(fact)
                or any(
                    _contains_restricted_or_sensitive(n, self.restricted_identifiers)
                    for n in fact.substantive_notes
                )
            ):
                raise VariantConflict(
                    "FILTER_UNCOVERED", f"筛选事实 {fact.fact_id[:10]} 无法安全表述", "filter"
                )
            facts.append(fact)
        rule = group[0].statement
        public_rule = rule.model_copy(update={"target": _public_name(rule)})
        try:
            metric, topic = variant_metric(public_rule, admitted, dimensions, facts)
            scalars = [metric["display_name"], metric["description"], rule.unit]
            if topic:
                scalars.append(topic[1]["markdown"])
            if any(_branch_fragment(value) for value in scalars):
                raise VariantConflict(_RESTRICTIONS.code, _RESTRICTIONS.message, "restrictions")
        except Invalid as exc:
            raise VariantConflict("PUBLIC_TEXT_UNSAFE", "专题内容不安全", "knowledge") from exc
        ref = admitted.metric_ref
        for fact in facts:
            field = fact.field_name.split(".")[-1].strip('"`').casefold()
            if (
                fact.needs_prose
                and fact.operator
                and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,47}", fact.public_field)
                and fact.public_field.casefold() == aliases.get(field, "").casefold()
                and not _restricted(fact.public_field, self._input_restrictions)
            ):
                destination, owner, text = (
                    (topic[0], topic[1]["ref"], topic[1]["markdown"])
                    if fact.spans else (path, ref, metric["description"])
                )
                self._executable_lines[destination][owner, text, public_filter_text(fact)] = (
                    fact.public_field
                )
        existing = [
            m for m in dataset["metrics"] if m["nonportable_extensions"][0]["data"]["ref"] == ref
        ]
        reused_existing = (
            len(existing) == 1
            and (ref in self.assets or ref in self.sql_variant_refs)
            and _variant_semantic_equal(existing[0], metric)
        )
        if existing != [metric] and not reused_existing:
            if ref in self.assets:
                for c in group:
                    c.conflict([self.assets[ref]], restricted=self.restricted_identifiers)
                return
            if ref in self.sql_variant_refs or any(
                obj["name"].casefold() == metric["name"].casefold()
                for obj in dataset["fields"] + dataset["metrics"]
            ):
                raise VariantConflict("METRIC_CONFLICT", "同名或同标识指标口径不同", "metrics")
            dataset["metrics"].append(metric)
        if topic:
            topic_path, doc = topic
            doc = self._variant_topic(topic_path, doc, reused_existing)
            if topic_path not in self.before:
                self.docs[topic_path] = doc
            grounded = [f for f in facts if f.spans and f.needs_prose]
            for fact, section in zip(grounded, doc["sections"], strict=True):
                spans = {tuple(s.model_dump().values()): s for s in fact.spans}
                self._bind_variant(doc, section, spans)
                for c in group[1:]:
                    if c.statement.statement_type == "filter" and any(
                        s in fact.spans for s in c.spans()
                    ):
                        c.paragraph = doc["ref"] + "#" + section["section_anchor"]
                        c.paragraph_sha256 = section["content_sha256"]
            facts = [
                f.model_copy(update={"knowledge_ref": doc["ref"]})
                if f.spans and f.needs_prose
                else f
                for f in facts
            ]
        for c in group:
            c.delivered_facts = facts
        if not model["datasets"]:
            model["datasets"].append(dataset)
            self.docs[path] = model
        else:
            for index, ds in enumerate(model["datasets"]):
                if ds["name"] == dataset["name"]:
                    model["datasets"][index] = dataset
                    break
        if ref not in self.sql_variant_refs:
            self.field_pairs.extend(
                dict(
                    old_field=admitted.physical_column_casing[key],
                    new_field=value,
                    target_asset=ref,
                    status="matched",
                )
                for key, value in (admitted.logical_fields | admitted.partition_fields).items()
            )
        self.physical.add(ref)
        self.sql_variant_refs.add(ref)
        self.variant_domains[ref] = group[0].statement.business_domain
        self.variant_dimension_fields[ref] = list(admitted.proven_dimensions)
        for c in group:
            c.route(
                "reuse" if ref in self.assets else "metric",
                ref,
                "已核实冻结快照的物理来源、粒度和逻辑字段，待人工审校",
            )

    def _grounded_inheritance(self, claim):
        rule = claim.statement
        if rule.statement_type != "filter" or not claim.sources or rule.exceptions:
            return set()
        keys = set(_inheritance_lines(rule.assertion))
        if not keys:
            return set()
        if id(claim) in self._public_rules:
            # Combined declarations already passed complete frozen-line verification.
            return keys & _inheritance_lines(self._public_rules[id(claim)].assertion).keys()
        if len(rule.assertion.splitlines()) == 1:
            sources = self._equivalent_excerpts(claim)
            if sources and all(set(_inheritance_lines(text)) == keys for text in sources):
                return keys
        elif len(pairs := source_pairs(claim)) == 1:
            pair, = pairs
            locations = list(_complete_filter_locations(
                claim, self._mapping_lines(pair), self.document_lines.get(pair, {})
            ))
            if len(locations) == len(claim.sources) and all(
                self._structural_line_allowed(rule, pair, n) for rows in locations for n in rows
            ):
                return keys
        return set()

    def _repeated_inheritance(self, claim, condition):
        key = _inherited_time(condition)
        return key and key in self._grounded_inheritance(claim)

    def _proved_time_range(self, candidate, claim, key):
        owner = candidate.claim.statement
        pairs = source_pairs(claim)
        if (len(candidate.temporal_dependencies) != 1 or len(pairs) != 1
                or pairs != source_pairs(candidate.claim)
                or claim.statement.object.casefold() != owner.object.casefold()
                or claim.statement.target.casefold() != owner.target.casefold()):
            return False
        pair, = pairs
        chains = _heading_chains(self._mapping_lines(pair))
        # Named intervals require their own governing section. Outer WHERE ranges
        # must come from a single verified WHERE section in this formula's scope.
        named = re.fullmatch(r"(?:继承|沿用)(\w段)指定的(?:时间范围条件|区间)", key)

        def governs(title):
            if named:
                return title == named[1]
            return re.fullmatch(r"where\s*(?:过滤条件|conditions)?", title or "", re.I)

        headings = [
            heading for n, chain in chains.items() if chain
            and (heading := chain[-1])[1] == n and governs(heading[2])
        ]
        if len(headings) != 1 or not self._structural_line_allowed(owner, pair, headings[0][1]):
            return False
        heading = headings[0]
        root = chains[heading[1]][:1]
        if not root or root[0][0] != 1 or any(
            chains.get(span.start_line, ())[:1] != root
            for peer in (candidate.claim, claim) for span in peer.spans()
        ):
            return False
        table = self._field_resolver(candidate).pinned_table()
        field, = candidate.temporal_dependencies
        if (not table or field in table.partition_columns
                or candidate.ambiguous or claim.statement.exceptions
                or any(s.anchor.get("project_id") != table.project_id for s in claim.sources)
                or not any(matches_value_type(table.column_type(field) or "", t)
                           for t in ("Date", "Timestamp"))):
            return False
        # A time role alone cannot prove a range, nor can an example or a snapshot key.
        bounds = {}
        for fact in candidate.filter_facts:
            if (fact.kind != "required" or not fact.spans
                    or fact.predicate not in candidate.evidence.required_filters):
                continue
            node = _sql_expression(fact.predicate)
            if (isinstance(node, (exp.LT, exp.LTE, exp.GT, exp.GTE))
                    and isinstance(node.this, exp.Column) and node.this.name.casefold() == field
                    and isinstance(node.expression, exp.Literal) and node.expression.is_string):
                fact_spans = {
                    (s.doc_id, s.version_id, s.start_line, s.end_line) for s in fact.spans
                }
                if any(
                    (
                        row.predicate == fact.predicate
                        or any(
                            (s.doc_id, s.version_id, s.start_line, s.end_line) in fact_spans
                            for s in row_spans
                        )
                    )
                    and peer is not None
                    and getattr(peer.statement, "object", "").casefold() != owner.object.casefold()
                    for row, row_spans, peer in candidate.rows
                ):
                    return False
                if any(
                    (span.doc_id, span.version_id) != pair
                    or heading not in chains.get(n, ())
                    or not self._structural_line_allowed(owner, pair, n)
                    for span in fact.spans for n in range(span.start_line, span.end_line + 1)
                ):
                    return False
                side = "upper" if isinstance(node, (exp.LT, exp.LTE)) else "lower"
                try:
                    value = datetime.fromisoformat(node.expression.this)
                except ValueError:
                    return False
                if value.tzinfo or side in bounds:
                    return False
                bounds[side] = value
        return len(bounds) == 2 and bounds["lower"] < bounds["upper"]

    def _admission(self, candidate, proof):
        evidence = candidate.evidence
        conditions = []
        structured = structured_evidence(candidate.claim) is not None
        exceptions = candidate.unresolved_exclusions.copy()
        inheritance = set()

        def covered(claim, text):
            key = _inherited_time(text)
            if not key or not claim or key not in self._grounded_inheritance(claim):
                return False
            if proof.admitted and self._proved_time_range(candidate, claim, key):
                return True
            if key not in inheritance:
                conditions.append(text)
                inheritance.add(key)
            return True

        for restriction in candidate.restrictions:
            rule = restriction.statement
            bucket = exceptions if rule.statement_type == "exception" else conditions
            text = rule.assertion
            lines = text.splitlines() if _inheritance_lines(text) else [text]
            bucket.extend(line for line in lines if not covered(restriction, line))
        for restriction in candidate.external_restrictions:
            rule = self._public_rules.get(id(restriction), restriction.statement)
            if rule is not restriction.statement:
                for line in _inheritance_lines(rule.assertion).values():
                    if not covered(restriction, line):
                        conditions.append(line)
                if not _requires_filter_proof(rule):
                    continue
            bucket = exceptions if rule.statement_type == "exception" else conditions
            bucket.append(rule.assertion)
            exceptions.extend(rule.exceptions)
            conditions.extend(
                c for c in rule.conditions if not self._repeated_inheritance(restriction, c)
            )
        precision = set()
        start = end = None
        unsafe = bool(
            validate_public_content(
                [
                    evidence.explanatory_notes,
                    evidence.formula,
                    evidence.filter_predicates,
                    [row.cells for row, _, _ in candidate.rows],
                ]
            )
        ) or any(unsafe_public_text(note) for row, _, _ in candidate.rows for note in row.notes)
        unsafe |= any(_unsafe_branch(c.statement) for c in candidate.external_restrictions)
        for claim in candidate.claims:
            rule = self._public_rules.get(id(claim), claim.statement)
            source_text = self._source_excerpts(claim)
            if rule.statement_type != "formula":
                unsafe |= _unsafe_branch(rule)
            if not _public_label_ok(
                _public_name(rule), self.restricted_identifiers, enforce_restricted=True
            ):
                unsafe = True
            if not isinstance(rule, Rule):
                # A dimension row contributes physical evidence, never public prose.
                # Preserve the input restrictions it had before field discovery.
                dimension = any(
                    owner is claim and row.dimension for row, _, owner in candidate.rows
                )
                assertion = _project(
                    rule.assertion,
                    source_text,
                    disclosure_identifiers(self._input_restrictions, self._evidence_identifiers)
                    if dimension
                    else self.restricted_identifiers,
                    allow_expression=True,
                    strict_sql=False,
                )
                unsafe |= assertion is None or bool(
                    validate_public_content([_public_name(rule), assertion])
                )
                continue
            unsafe |= bool(
                validate_public_content(
                    [
                        _public_name(rule),
                        rule.object,
                        rule.applicable_scope,
                        rule.business_domain,
                        rule.grain,
                        rule.unit,
                        rule.precision,
                    ]
                )
            )
            if rule.statement_type == "formula":
                description = _metric_description(rule, source_text, self.restricted_identifiers)
                unsafe |= description is None
                public = self._formula_projection(candidate, claim, admitted=bool(proof.admitted))
                unsafe |= public is None or _unsafe_branch(public)
                rule = public or rule
            unsafe |= any(
                _project(value, source_text, self.restricted_identifiers) is None
                for value in rule.exceptions
            )
            exceptions.extend(rule.exceptions)
            if (
                rule.statement_type == "exception"
                and rule.assertion not in exceptions
                and not any(
                    owner is claim and row.predicate in evidence.required_filters
                    for row, _, owner in candidate.rows
                )
            ):
                exceptions.append(rule.assertion)
            if structured:
                if rule.effective_from:
                    start = max(start or rule.effective_from, rule.effective_from)
                if rule.effective_to:
                    end = min(end or rule.effective_to, rule.effective_to)
            else:
                start = start or rule.effective_from
                end = end or rule.effective_to
            if rule.precision and rule.precision != "不适用":
                precision.add(rule.precision)
            # Filter claims include explanatory cells and examples as evidence;
            # keep substantive mandatory conditions stated inside note cells.
            excluded = set()
            for row, _, owner in candidate.rows:
                if owner is not claim:
                    continue
                optional = row.filter_kind in (
                    "exploratory",
                    "example",
                    "default_adjustable",
                    "default_unconfirmed",
                )
                if optional:
                    excluded.add(row.predicate)
                if row.filter_kind == "example":
                    excluded.update(row.projected_notes)
                excluded.update(
                    note.strip().strip("`")
                    for note in row.notes
                    if optional or not is_substantive_note_condition(note)
                )
            for condition in rule.conditions:
                value = condition.strip().strip("`")
                if value in excluded or self._repeated_inheritance(claim, condition):
                    continue
                if proof.admitted and value in evidence.filter_predicates:
                    continue
                if not any(
                    owner is claim and value in (row.predicate, *row.notes)
                    for row, _, owner in candidate.rows
                ):
                    unsafe |= _project(condition, source_text, self.restricted_identifiers) is None
                conditions.append(condition)
        seen_conditions = {c.strip().strip("`") for c in conditions}
        for row, _, owner in candidate.rows:
            if row.filter_kind not in ("required", "note_only"):
                continue
            for note in row.notes:
                cleaned = note.strip().strip("`")
                if covered(owner, cleaned):
                    continue
                if (
                    cleaned
                    and cleaned not in seen_conditions
                    and is_substantive_note_condition(note)
                ):
                    seen_conditions.add(cleaned)
                    conditions.append(note)
        return evaluate_metric_admission(
            proof,
            conditions=conditions,
            exceptions=exceptions,
            effective_from=start,
            effective_to=end,
            precision=next(iter(precision), None) if len(precision) <= 1 else "多项精度约束",
            unrecoverable_filter=candidate.unrecoverable_filter,
            business_conflict=candidate.period_conflict
            or bool(structured and start and end and start > end),
            sibling_ambiguous=candidate.ambiguous,
            explicit_grain_invalid=candidate.explicit_grain_invalid,
            public_text_unsafe=unsafe,
        )

    def _plan_variants(self, *, rejected_declarations=None):
        # Structural filters need a unique owner and complete frozen proof before
        # either document-local or cross-document restriction routing.
        structural = {
            id(c)
            for c in self.claims
            if _contains_provenance(c.statement)
            or explanatory_note(self, c)
            or _distribution_candidate(c, self._mapping_lines)
            or _inferred_dimension(c.statement)
            or (c.statement.statement_type == "filter" and _declaration_identifiers(c.statement))
        }
        all_targets = set()
        owner_aliases = {}
        for c in self.claims:
            if c.statement.statement_type == "formula":
                aliases = {name for _, name in self._expand_synonyms(_target_keys(c.statement))}
                owner_aliases[id(c)] = aliases
                all_targets.update(aliases)
        for name, assets in self.names.items():
            if any(a.kind in ("metric", "pending_metric") for a in assets):
                all_targets.add(name)
        for claim in self.claims:
            if claim.statement.statement_type in ("filter", "exception", "boundary"):
                if self._published_metric_matches(
                    claim.statement, kinds=("metric", "pending_metric"), legacy_ungrounded=True
                ):
                    all_targets.add(claim.statement.target.casefold())
        documents = defaultdict(list)
        for claim in self.claims:
            if id(claim) in structural:
                continue
            for pair in source_pairs(claim) or {None}:
                documents[pair].append(claim)
        candidates = []
        routed = set()
        for pair, claims in documents.items():
            rejected = []
            variants, ambiguous = document_variants(
                claims,
                self.document_texts.get(pair, ""),
                self.document_lines.get(pair, {}),
                self.sql_variant_evidence,
                all_targets=all_targets,
                frozen_formula_targets=self.dropped_doc_targets.get(
                    pair, self.frozen_formula_targets
                ),
                owner_aliases=owner_aliases,
                rejected=rejected,
                excluded_spans=self.excluded_spans,
                restricted_identifiers=self.restricted_identifiers,
                dropped_lines=self.dropped_filter_lines.get(pair),
            )
            candidates.extend(variants)
            for formula in rejected:
                self._block_claims(
                    [formula],
                    "",
                    [
                        AdmissionBlocker(
                            code="EVIDENCE_MISSING",
                            location="formula",
                            message="公式或物理回执与冻结原文不符",
                        )
                    ],
                )
                routed.add(id(formula))
            for peer in ambiguous:
                peer.route(
                    "review_blocker",
                    "",
                    f"[{_AMBIGUOUS_OWNER.code}] {_AMBIGUOUS_OWNER.message}",
                    code=_AMBIGUOUS_OWNER.code,
                )
                routed.add(id(peer))
        # Only document-local siblings can contribute SQL proof. Other verified
        # restrictions remain obligations, even when they carry only prose or synonyms.
        associated = structural | routed | {
            id(c) for candidate in candidates for c in candidate.claims
        }
        owners = defaultdict(list)
        for candidate in candidates:
            for key in self._expand_synonyms(_target_keys(candidate.claim.statement)):
                owners[key].append(candidate)
        for claim in self.claims:
            rule = claim.statement
            if id(claim) in associated or rule.statement_type not in (
                "exception",
                "filter",
                "boundary",
            ):
                continue
            explicit = has_explicit_mapping(claim)
            # An independent mapping cannot discharge an execution obligation.
            if not explicit and (
                contains_abbreviated_aggregate(rule.assertion)
                or not _business_compatible(
                    rule,
                    restricted=self.restricted_identifiers,
                    source_text=self._source_excerpts(claim),
                )
            ):
                continue
            rule_scope = "不适用" if _inherited_provenance_scope(rule) else _norm_scope(
                rule.applicable_scope
            )
            matching = {
                id(c): c
                for key in self._expand_synonyms(_target_keys(rule))
                for c in owners.get(key, ())
                if (
                    rule_scope == _norm_scope(c.claim.statement.applicable_scope)
                    or rule_scope in ("全部", "不适用")
                    or (
                        structured_evidence(c.claim) is None
                        and _norm_scope(c.claim.statement.applicable_scope) in ("全部", "不适用")
                    )
                )
                and overlaps(
                    rule.effective_from,
                    rule.effective_to,
                    c.claim.statement.effective_from,
                    c.claim.statement.effective_to,
                )
            }
            # A dropped owner's sibling cannot re-enter via the prose fallback.
            for key, candidate in list(matching.items()):
                if structured_evidence(candidate.claim) is None:
                    continue
                aliases = owner_aliases[id(candidate.claim)]
                reserved = set(self.frozen_formula_targets)
                for pair in source_pairs(candidate.claim) | source_pairs(claim):
                    reserved.update(self.dropped_doc_targets.get(pair, ()))
                    for sibling in documents[pair]:
                        reserved.update(owner_aliases.get(id(sibling), ()))
                named = {rule.target.casefold(), rule.object.casefold()} & reserved
                if named - aliases:
                    del matching[key]
            for candidate in matching.values():
                if explicit:
                    candidate.external_restrictions.append(claim)
                else:
                    candidate.restrictions.append(claim)
                if len(matching) > 1:
                    candidate.ambiguous = True
        proofs = []
        # An empty lookup never proves a binding but still checks syntax and sources.
        catalog = self.zone_b_catalog or PinnedZoneBCatalog(b_snapshot_ref="unavailable")
        for candidate in candidates:
            evidence = candidate.evidence
            group = candidate.claims
            if any(id(c) in routed for c in group):
                routed.update(id(c) for c in group)
                self._review_variant(group, evidence, [_AMBIGUOUS_OWNER])
                continue
            routed.update(id(c) for c in group)
            if (
                candidate.filter_mismatch
                or candidate.has_unsettled_evidence()
                or (not candidate.ambiguous and candidate.has_conflicting_filter_roles())
            ):
                self._review_variant(
                    group,
                    evidence,
                    [
                        AdmissionBlocker(
                            code="FILTER_EVIDENCE_MISMATCH",
                            message="原文筛选行与结构化证据不一致或归属不明，请核对条件、角色和出处",
                            location="filter",
                        )
                    ],
                )
                continue
            if any(f.kind == "default_unconfirmed" for f in candidate.filter_facts):
                self._review_variant(
                    group,
                    evidence,
                    [
                        AdmissionBlocker(
                            code="FILTER_MANDATORY_UNPROVEN",
                            message="原文仅给出历史频次，无法判定是否为强制过滤或可调整默认，请补充确认",
                            location="filter",
                        )
                    ],
                )
                continue
            proof = prove_sql_variant(evidence, catalog)
            # Wave G permits an unsupported formula to remain pending. Independently
            # verified, competing source declarations require ownership review.
            if candidate.composed_sources:
                conflicts = [b for b in proof.blockers if b.code == "MULTI_SOURCE_UNSUPPORTED"]
                if conflicts:
                    self._review_variant(group, evidence, conflicts)
                    continue
            if (
                not evidence.source_tables
                and structured_evidence(candidate.claim) is None
                and not self._mapping_context_ok(candidate.claim)
                and any(
                    path.startswith("mappings/") and doc["ontology_ref"]["name"] == evidence.domain
                    for path, doc in self.before.items()
                )
            ):
                self._review_variant(group, evidence, [_METRIC_COLLISION])
                continue
            proofs.append((candidate, proof))

        rejected = self._prepare_public_fields((c for c, _ in proofs), routed)
        if rejected_declarations is not None:
            rejected_declarations.update(rejected)
        verified = []
        for candidate, proof in proofs:
            evidence = candidate.evidence
            group = candidate.claims
            decision = self._admission(candidate, proof)
            if decision.outcome in (AdmissionOutcome.CONFLICT, AdmissionOutcome.REVIEW_REQUIRED):
                blockers = [b for b in proof.blockers if b.code in decision.blocking_codes]
                if "BUSINESS_CONFLICT" in decision.blocking_codes:
                    blockers.append(
                        AdmissionBlocker(
                            code="BUSINESS_CONFLICT", location="period", message="证据生效期无交集"
                        )
                    )
                if candidate.ambiguous:
                    blockers.append(_AMBIGUOUS_OWNER)
                if candidate.explicit_grain_invalid:
                    blockers.append(
                        AdmissionBlocker(
                            code="GRAIN_MISMATCH" if candidate.grain_conflict else "GRAIN_UNPROVEN",
                            message="invalid grain",
                            location="grain",
                        )
                    )
                if "PUBLIC_TEXT_UNSAFE" in decision.blocking_codes:
                    blockers.append(_RESTRICTIONS)
                self._review_variant(group, evidence, blockers or [_METRIC_COLLISION])
            else:
                verified.append((candidate, proof, decision))
        return routed, verified

    def _dated_ref(self, rule, filters, period, *, canonicalize=True):
        return self._variant_ref(
            rule.business_domain,
            rule.target,
            filters,
            scope=digest(rule.applicable_scope, period),
            canonicalize=canonicalize,
        )

    def _pending_variant_refs(self, rule, filters, raw_scope, period):
        filter_forms = [(filters, True), (filters, False)]
        if len(filters) == 1:
            filter_forms.append(([f"({filters[0]})"], False))
        refs = set()
        scoped_rule = rule.model_copy(update={"applicable_scope": raw_scope}) if raw_scope else None
        for cand_filters, canonicalize in filter_forms:
            refs.add(
                self._variant_ref(
                    rule.business_domain,
                    rule.target,
                    cand_filters,
                    canonicalize=canonicalize,
                )
            )
            if raw_scope:
                refs.add(
                    self._variant_ref(
                        rule.business_domain,
                        rule.target,
                        cand_filters,
                        scope=raw_scope,
                        canonicalize=canonicalize,
                    )
                )
                refs.add(
                    self._dated_ref(
                        scoped_rule,
                        cand_filters,
                        period,
                        canonicalize=canonicalize,
                    )
                )
        return refs

    def _materialize_variants(self, verified):
        by_legacy_ref = defaultdict(list)
        contexts = {}
        mounted_in_batch = []
        for candidate, proof, decision in verified:
            if any(c.destination in ("review_blocker", "conflict") for c in candidate.claims):
                continue
            ev = candidate.evidence
            filters = proof.admitted.required_filters if proof.admitted else proof.rewritten_filters
            legacy = self._variant_ref(ev.domain, ev.metric_name, filters)
            by_legacy_ref[legacy].append((candidate, proof, filters, decision))
        for legacy, items in sorted(by_legacy_ref.items()):
            windows = defaultdict(set)
            for candidate, _, filters, _ in items:
                rule = candidate.claim.statement
                scope = rule.applicable_scope
                norm_scope = _norm_scope(scope)
                if norm_scope not in windows:
                    # Include previously registered periods of this exact filter variant,
                    # normalizing internal scope whitespace and legacy pre-unnest filter refs.
                    matches = self._metric_matcher(rule.target, rule.business_domain)
                    for asset in self.assets.values():
                        if asset.kind != "pending_metric" or not matches(asset):
                            continue
                        raw_scope = asset_applicable_scope(asset, rule, docs=self.docs)
                        if _norm_scope(raw_scope) != norm_scope:
                            continue
                        previous = window(asset)
                        if asset.ref in self._pending_variant_refs(
                            rule, filters, raw_scope, previous
                        ):
                            windows[norm_scope].add(previous)
                windows[norm_scope].add((rule.effective_from, rule.effective_to))
            for candidate, proof, filters, decision in sorted(
                items, key=lambda v: v[0].claim.statement.applicable_scope
            ):
                rule = candidate.claim.statement
                group = candidate.claims
                norm_scope = _norm_scope(rule.applicable_scope)
                scoped = self._variant_ref(
                    rule.business_domain, rule.target, filters, scope=rule.applicable_scope
                )
                prior_notes = "；".join(
                    filter(
                        None,
                        (
                            _norm_scope(n)
                            for n in (
                                proof.admitted.explanatory_notes
                                if proof.admitted
                                else candidate.evidence.explanatory_notes
                            )
                        ),
                    )
                )
                same_target = self._metric_matcher(rule.target, rule.business_domain)
                canonical_filters = _canonical_filter_list(filters)
                period = (rule.effective_from, rule.effective_to)
                matched_prior = None
                overlap_period_asset = None
                has_other_scope = False
                overlapping_pending = None
                for asset in self.assets.values():
                    if not same_target(asset):
                        continue
                    asset_scope = asset_applicable_scope(
                        asset, rule, docs=self.docs, notes=prior_notes
                    )
                    if asset.kind == "metric":
                        asset_filters = _canonical_filter_list(
                            (asset.payload.get("nonportable_extensions") or [{}])[0]
                            .get("data", {})
                            .get("required_filters")
                            or ()
                        )
                        same_variant = asset_filters == canonical_filters
                    else:
                        prev_win = window(asset)
                        same_variant = asset.ref in self._pending_variant_refs(
                            rule, filters, asset_scope, prev_win
                        )
                    if not same_variant:
                        continue
                    norm_asset_scope = _norm_scope(asset_scope) if asset_scope else ""
                    if asset_scope and norm_asset_scope == norm_scope:
                        if window(asset) == period:
                            matched_prior = asset
                        elif overlaps(*period, *window(asset)):
                            overlap_period_asset = asset
                    elif asset_scope and norm_asset_scope != norm_scope:
                        has_other_scope = True
                        if (
                            asset.kind == "pending_metric"
                            and (
                                norm_scope in ("全部", "不适用")
                                or norm_asset_scope in ("全部", "不适用")
                            )
                            and overlaps(*period, *window(asset))
                        ):
                            overlapping_pending = asset
                prior = self.assets.get(legacy)
                ref = legacy
                if matched_prior is not None:
                    ref = matched_prior.ref
                elif scoped in self.assets or len(windows) > 1 or has_other_scope:
                    ref = scoped
                elif prior:
                    prior_scope = asset_applicable_scope(
                        prior, rule, docs=self.docs, notes=prior_notes
                    )
                    ref = (
                        scoped if prior_scope and _norm_scope(prior_scope) != norm_scope else legacy
                    )
                periods = windows[norm_scope]
                if any(other != period and overlaps(*period, *other) for other in periods):
                    self._block_claims(
                        group,
                        overlap_period_asset.ref if overlap_period_asset else ref,
                        [_METRIC_COLLISION],
                    )
                    continue
                if any(period) and matched_prior is None:
                    dated = self._dated_ref(rule, filters, period)
                    current = self.assets.get(ref)
                    if dated in self.assets or (
                        len(periods) > 1 and (not current or window(current) != period)
                    ):
                        ref = dated
                missing_facts = [
                    fact for fact in candidate.filter_facts if fact.missing_condition_label
                ]
                if missing_facts:
                    blockers = [
                        AdmissionBlocker(
                            code="FILTER_CONDITION_MISSING",
                            message=(f"原文第 {span.start_line} 行，" if span else "")
                            + fact.missing_condition_label,
                            location="filter",
                        )
                        for fact in missing_facts
                        for span in fact.spans or (None,)
                    ]
                    self._block_claims(group, ref, blockers)
                    continue
                if decision.outcome is AdmissionOutcome.PENDING:
                    published_conflict = next(
                        (
                            asset
                            for asset in self._published_metric_matches(
                                rule,
                                kinds=("metric", "pending_metric"),
                                legacy_ungrounded=True,
                                overlap_default_scope=True,
                            )
                            if asset.kind == "metric"
                            or (asset.ref != ref and not same_target(asset))
                        ),
                        None,
                    )
                    if published_conflict is not None:
                        self._block_claims(group, published_conflict.ref, [_METRIC_COLLISION])
                        continue
                if decision.outcome is AdmissionOutcome.EXECUTABLE:
                    published_conflict = overlapping_pending or next(
                        (
                            asset
                            for asset in self._published_metric_matches(
                                rule,
                                kinds=("metric", "pending_metric"),
                                legacy_ungrounded=True,
                                overlap_default_scope=True,
                            )
                            if (asset.kind == "pending_metric" and asset.ref != ref)
                            or (asset.ref != ref and not same_target(asset))
                        ),
                        None,
                    )
                    if published_conflict is not None:
                        self._block_claims(group, published_conflict.ref, [_METRIC_COLLISION])
                        continue
                rule_synonyms = self._expand_synonyms(_target_keys(rule))
                if any(
                    other_ref != ref
                    and other_rule.business_domain == rule.business_domain
                    and (
                        _norm_scope(other_rule.applicable_scope) == norm_scope
                        or (
                            other_outcome is not decision.outcome
                            and (
                                norm_scope in ("全部", "不适用")
                                or _norm_scope(other_rule.applicable_scope) in ("全部", "不适用")
                            )
                        )
                    )
                    and overlaps(
                        rule.effective_from,
                        rule.effective_to,
                        other_rule.effective_from,
                        other_rule.effective_to,
                    )
                    and bool(rule_synonyms & _target_keys(other_rule))
                    and (
                        other_rule.target != rule.target
                        or other_outcome is not decision.outcome
                        or other_filters == canonical_filters
                    )
                    for other_ref, other_rule, other_outcome, other_filters in mounted_in_batch
                ):
                    self._block_claims(group, ref, [_METRIC_COLLISION])
                    continue
                binding = (
                    proof.admitted
                    if decision.outcome is AdmissionOutcome.EXECUTABLE
                    else candidate.evidence.business_context()
                )
                context = (
                    binding,
                    rule.model_dump(exclude={"assertion", "formula", "display_label"}),
                    candidate.evidence.formula,
                    split_top_level_assignment(rule.formula or "")[1],
                )
                if ref in contexts and contexts[ref] != context:
                    self._block_claims(group, ref, [_METRIC_COLLISION])
                    continue
                contexts[ref] = context
                try:
                    if decision.outcome is AdmissionOutcome.EXECUTABLE:
                        if ref in self.unbound_variant_refs:
                            raise VariantConflict("METRIC_CONFLICT", "指标标识已占用", "metrics")
                        self._mount_variant(
                            candidate,
                            proof.admitted.model_copy(update={"metric_ref": ref}),
                            candidate.filter_facts,
                        )
                    else:
                        self._mount_unbound_variant(
                            candidate,
                            ref,
                            filters,
                            proof.blockers,
                            decision,
                        )
                except VariantConflict as exc:
                    blocker = AdmissionBlocker(
                        code=exc.code, message=str(exc), location=exc.location
                    )
                    self._block_claims(group, ref, [blocker])
                else:
                    mounted_in_batch.append((ref, rule, decision.outcome, canonical_filters))
        self._index_assets(self.docs)
        for ref in sorted(self.sql_variant_refs | self.unbound_variant_refs):
            asset = self.assets[ref]
            for name in _aliases(asset):
                if not any(existing.ref == ref for existing in self.names[name]):
                    self.names[name].append(asset)

    def reset_outputs(self):
        self.docs = deepcopy(self.before)
        self.bindings.clear()
        self.process_paragraphs.clear()
        self.unassigned.clear()
        self.physical.clear()
        self.sql_variant_refs.clear()
        self.unbound_variant_refs.clear()
        self.variant_dimension_fields.clear()
        self.variant_domains.clear()
        self.field_pairs.clear()
        self.augmented.clear()
        self._concept_targets.clear()
        self.owners = {p: doc for p, doc in self.docs.items() if p.startswith("ontology/")}
        self._index_assets(self.docs)
        self.before_metric_refs = {a.ref for a in self.assets.values() if a.kind == "metric"}
        self._index_names()

    def _index_names(self):
        self.names.clear()
        for asset in self.assets.values():
            for name in _aliases(asset):
                self.names[name].append(asset)

    def _refresh_variant_dimensions(self):
        """Rebind variant dimensions after same-batch Mapping assets exist."""
        if not self.variant_dimension_fields:
            return
        self._index_assets(self.docs)
        for path, model in self.docs.items():
            if not path.startswith("semantic_models/") or not model.get("datasets"):
                continue
            model_name = model.get("name")
            for dataset in model["datasets"]:
                for metric in dataset.get("metrics", ()):
                    data = metric.get("nonportable_extensions", [{}])[0].get("data", {})
                    ref = data.get("ref")
                    if ref not in self.variant_dimension_fields:
                        continue
                    dimensions = supported_dimensions(
                        self.assets,
                        model_name,
                        dataset["name"],
                        self.variant_dimension_fields[ref],
                    )
                    if ref in self.before_metric_refs and not set(
                        data.get("supported_dimensions", ())
                    ).issubset(dimensions):
                        raise PlanBlocker("MAPPING_AMBIGUOUS", "新映射使已有指标的可用维度不再唯一")
                    if dimensions:
                        data["supported_dimensions"] = dimensions
                    else:
                        data.pop("supported_dimensions", None)

    def _verify_variant_facts(self):
        self._index_assets(self.docs)
        variant_refs = self.sql_variant_refs | self.unbound_variant_refs
        for c in self.claims:
            if c.ref not in variant_refs or c.statement.statement_type != "formula":
                continue
            asset = self.assets.get(c.ref)
            topics = (
                [
                    self.assets[r["ref"]].payload
                    for r in asset.payload.get("knowledge_refs", ())
                    if r["ref"] in self.assets
                ]
                if asset
                else []
            )
            check = verify_delivered_facts(
                asset, topics, c.delivered_facts, topic_bindings=self.bindings
            )
            if not check["ok"]:
                self._block_claims(
                    [c],
                    c.ref,
                    [
                        AdmissionBlocker(
                            code="FILTER_UNCOVERED",
                            location="filter",
                            message=f"筛选事实 {m['fact_id'][:10]}：{m['reason']}",
                        )
                        for m in check["missing"]
                    ],
                )

    def build(self):
        try:
            if self.docs != self.before or self.sql_variant_refs or self.unbound_variant_refs:
                self.reset_outputs()
            return self._build_staged()
        except Exception:
            self.reset_outputs()
            self.blocked_targets.clear()
            self.review_blockers.clear()
            for c in self.claims:
                c.other.clear()
                c.mapping_refs.clear()
                c.topic_owners.clear()
                c.delivered_facts = []
                c.unbound_evidence.clear()
                c.paragraph = c.paragraph_sha256 = ""
                c.route("", "", "")
            raise

    def _complete_provenance_item(self, source):
        anchor = source.anchor
        lines = self._mapping_lines((anchor["doc_id"], anchor["version_id"]))
        item = lines[anchor["start_line"] - 1:anchor["end_line"]]
        if _inside_fence(lines, anchor["start_line"]) or any(map(_indented_code, item)):
            return False
        following = next((lines[i] for i in range(anchor["end_line"], len(lines))
                          if lines[i].strip()), "")
        return not following.startswith((" ", "\t"))

    def _provenance_routes(self, variants):
        technical = {}
        for claim in self.claims:
            known = _contains_provenance(claim.statement)
            if not known:
                if not claim.sources or any(
                    s.anchor.get("end_line") != s.anchor.get("start_line", 0) + 1
                    for s in claim.sources
                ):
                    continue
            excerpts = self._equivalent_excerpts(
                claim, check_excluded=False, single_line=False
            ) if claim.sources else ()
            if known or (
                excerpts
                and all(e.startswith("#") and _technical_assignment(e) for e in excerpts)
                and len({_technical_assignment(e) for e in excerpts}) == 1
            ):
                technical[id(claim)] = excerpts
        if not technical:
            return set()

        def identities(claim):
            rule = claim.statement
            keys = ("project_id", "release_id", "doc_id", "version_id")
            return {
                (rule.business_domain, rule.target.casefold(), *(s.anchor.get(k) for k in keys))
                for s in claim.sources
            }

        owners = set()
        for claim in self.claims:
            rule = claim.statement
            if id(claim) in technical:
                continue
            if (rule.statement_type not in ("skip", "reference") and not claim.blocker_code
                    and claim.sources and (excerpts := self._equivalent_excerpts(
                        claim, single_line=False
                    ))
                    and (id(claim) in variants or _business_compatible(
                        self._public_rules.get(id(claim), rule),
                        restricted=self.restricted_identifiers,
                        source_text=excerpts,
                    ))
                    and not any(_title_only(rule, text) for text in excerpts)
                    and is_substantive_note_condition(rule.assertion, standalone=True)
                    and (id(claim) not in variants or rule.statement_type == "formula")):
                owners.update(identities(claim))
        for claim in self.claims:
            if (id(claim) in technical and claim.sources and identities(claim) <= owners
                    and not has_explicit_mapping(claim) and not claim.mapping_evidence
                    and is_pure_provenance_metadata(claim.statement, technical[id(claim)])
                    and all(self._complete_provenance_item(s) for s in claim.sources)):
                claim.route("skip", "", "技术溯源元数据，保留溯源证据，无需生成业务规则")
                variants.add(id(claim))
        return technical.keys() - variants

    def _build_staged(self):
        self.blocked_targets.clear()
        self.review_blockers.clear()
        for c in self.claims:
            c.route("", "", "")
            c.paragraph = c.paragraph_sha256 = ""
            c.mapping_refs.clear()
            c.topic_owners.clear()
            c.unbound_evidence.clear()
            c.delivered_facts = []
            c.other.clear()
        self.restricted_identifiers.difference_update(self._derived_identifiers)
        # Extraction also discovers physical names. Only explicit restrictions veto
        # the exact logical field occurrence in an admitted executable fact.
        self._input_restrictions = self.restricted_identifiers.copy()
        self.restricted_identifiers = disclosure_identifiers(
            self._input_restrictions, self._evidence_identifiers
        )
        if self.warehouse:
            rejected_declarations = set()
            variants, verified = self._plan_variants(rejected_declarations=rejected_declarations)
        else:
            variants, verified = set(), []
            rejected_declarations = self._prepare_public_fields([], variants)
        self._derived_identifiers = self.restricted_identifiers - self._input_restrictions
        rejected_declarations.update(self._provenance_routes(variants))
        for claim in self.claims:
            rule = self._public_rules.get(id(claim), claim.statement)
            if id(claim) in variants:
                continue
            if (
                self.warehouse
                and rule.statement_type in ("exception", "filter", "boundary")
                and not (
                    explanatory_note(self, claim)
                    and any(
                        other is not claim
                        and other.statement.statement_type in ("definition", "scenario", "formula")
                        and other.statement.business_domain == rule.business_domain
                        and other.statement.target.casefold() == rule.target.casefold()
                        for other in self.claims
                    )
                )
            ):
                published = next(
                    iter(
                        self._published_metric_matches(
                            rule, legacy_ungrounded=True, overlap_default_scope=True
                        )
                    ),
                    None,
                )
                if published:
                    self._block_claims([claim], published.ref, [_METRIC_COLLISION])
                    continue
            # Keep the original grain for binding checks and publish only its safe projection.
            if (
                rule.statement_type == "definition"
                and has_explicit_mapping(claim)
                and _restricted(rule.grain, self._derived_identifiers)
            ):
                rule = rule.model_copy(update={"grain": "不适用"})
                if re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", claim.statement.grain):
                    self._public_rules[id(claim)] = rule
            if (isinstance(rule, Rule) and not rule.formula
                    and _public_formula_annotations(rule) is None):
                code, message = _RESTRICTIONS.code, _RESTRICTIONS.message
            elif (not _contains_provenance(claim.statement)
                    and contains_abbreviated_aggregate(rule.assertion)):
                code, message = "AGGREGATE_OWNER_UNPROVEN", "请核对同篇文档中唯一的完整聚合公式依据"
            elif (
                _contains_provenance(claim.statement)
                or id(claim) in rejected_declarations
                or not _business_compatible(
                    rule,
                    restricted=self.restricted_identifiers,
                    source_text=self._source_excerpts(claim),
                )
            ):
                code, message = (
                    "BUSINESS_RULE_UNSUPPORTED",
                    "业务规则含未核实的公式或物理条件，请核对指标归属",
                )
            else:
                continue
            claim.route("review_blocker", "", f"[{code}] {message}", code=code)
            target_ref = self._variant_ref(rule.business_domain or "unassigned", rule.target)
            self.blocked_targets.add(rule.target)
            self.review_blockers.append(
                dict(
                    code=code,
                    location="assertion",
                    message=message,
                    target_ref=target_ref,
                )
            )
        # Freeze ownership before exclusions. A blocked sibling's filter must
        # never migrate to another target when a late collision forces a retry.
        while True:
            self._isolate_blocked(verified)
            active = [c for c in self.claims if c.destination not in ("review_blocker", "conflict")]
            if not active:
                self.reset_outputs()
                return []
            staged = NativePlan(
                self.before,
                active,
                self.warehouse,
                zone_b_catalog=self.zone_b_catalog,
                document_texts=self.document_texts,
                document_lines=self.document_lines,
                sql_variant_evidence=self.sql_variant_evidence,
                excluded_spans=self.excluded_spans,
                restricted_identifiers=self.restricted_identifiers,
                dropped_filter_lines=self.dropped_filter_lines,
            )
            staged._derived_identifiers = self._derived_identifiers
            staged._input_restrictions = self._input_restrictions
            staged._public_rules = self._public_rules
            staged._metadata_owners = self._metadata_owners
            for path, doc in self.draft_docs.items():
                staged.include_draft(path, doc)
            staged._materialize_variants(verified)
            if not staged.review_blockers and not any(c.destination == "conflict" for c in active):
                staged._plan_business(variants)
                if not staged.review_blockers and not any(
                    c.destination == "conflict" for c in active
                ):
                    staged._refresh_variant_dimensions()
                    staged._verify_variant_facts()
            if not any(
                c.destination == "review_blocker" or c.destination == "conflict" for c in active
            ):
                if (
                    staged.warehouse
                    and (staged.physical or staged.bindings or staged.unbound_variant_refs)
                    and next(validate_tree(staged.docs, "warehouse"), None)
                ):
                    raise PlanBlocker("VARIANT_CONFLICT", "指标与映射未通过整树校验")
                changes = staged._changes()
                staged.claims = self.claims
                staged.review_blockers = self.review_blockers
                staged.blocked_targets = self.blocked_targets
                self.__dict__.update(vars(staged))
                return changes
            self.review_blockers.extend(staged.review_blockers)
            for c in active:
                c.mapping_refs.clear()
                c.topic_owners.clear()
                c.paragraph = c.paragraph_sha256 = ""
                c.delivered_facts.clear()
                c.unbound_evidence.clear()
                if c.destination not in ("review_blocker", "conflict", "skip"):
                    c.route("", "", "")

    @property
    def blocker_diagnostics(self):
        """Group direct decisions by frozen source, counting collateral separately."""
        result = {}
        for claim in self.claims:
            if claim.destination not in ("review_blocker", "conflict"):
                continue
            key = claim.statement.business_domain, _norm_operand(claim.statement.target)
            entry = result.setdefault(key, {"direct": [], "collateral_count": 0})
            if claim.dependency_cause == "same_target_collateral":
                entry["collateral_count"] += 1
            elif not claim.dependency_cause:
                entry["direct"].append({
                    "codes": tuple(dict.fromkeys(k.split(":")[0] for k in claim.diagnostics))
                    or (claim.blocker_code or claim.destination,),
                    "sources": tuple(claim.spans()),
                })
        return result

    def _isolate_blocked(self, verified):
        """Close over targets, inseparable siblings and downstream business references."""

        def key(claim):
            rule = claim.statement
            return rule.business_domain, _norm_operand(rule.target)

        blocked = {}
        unsafe_spans = set()
        shorthand = set()
        for claim in self.claims:
            rule = claim.statement
            target = key(claim)
            if claim.destination in ("review_blocker", "conflict"):
                blocked.setdefault(target, claim.reason)
                if validate_public_content(rule.assertion):
                    unsafe_spans.update(tuple(s.model_dump().values()) for s in claim.spans())
                if contains_abbreviated_aggregate(rule.assertion):
                    shorthand.update((pair, target[1]) for pair in source_pairs(claim))

        if not blocked:
            return

        direct_targets = set(blocked)
        dependents = defaultdict(set)
        proven_executable = {
            id(c)
            for candidate, _, decision in verified
            if decision.outcome is AdmissionOutcome.EXECUTABLE
            for c in candidate.claims
        }
        proven_columns = {}
        if self.zone_b_catalog is not None:
            by_fqn = {t.table_fqn.casefold(): t.columns for t in self.zone_b_catalog.tables}
            for candidate, _, _ in verified:
                cols = set()
                for src in candidate.evidence.source_tables:
                    cols.update(
                        _norm_operand(c) for c in by_fqn.get(src.strip().strip("`").casefold(), ())
                    )
                if cols:
                    for c in candidate.claims:
                        proven_columns[id(c)] = cols

        sql_metric_targets = {
            (c.statement.business_domain, _norm_operand(c.statement.target))
            for c in self.claims
            if c.statement.statement_type == "formula"
            and is_sql_metric_expression(split_top_level_assignment(c.statement.formula or "")[1])
        }
        prose_arithmetic = re.compile(r"(?:加上|减去|乘以|除以|扣减|扣除|[加减乘除])")

        for claim in self.claims:
            rule = claim.statement
            target = key(claim)
            if rule.statement_type == "scenario":
                names = rule.metric_names
            elif rule.statement_type == "formula":
                if id(claim) in proven_executable:
                    continue
                _, rhs = split_top_level_assignment(rule.formula or "")
                is_sql = is_sql_metric_expression(rhs)
                names = set(_operands(rule.formula or "", isolating=True))
                if not is_sql:
                    for operand in list(names):
                        if prose_arithmetic.search(operand):
                            for part in prose_arithmetic.split(operand):
                                cleaned = _norm_operand(part)
                                if cleaned and any(ch.isalpha() or ch == "_" for ch in cleaned):
                                    names.add(cleaned)
                else:
                    if columns := proven_columns.get(id(claim)):
                        names = names.difference(columns)
                    for operand in list(names):
                        if "." in operand:
                            suffix = _norm_operand(operand.rsplit(".", 1)[-1])
                            if (rule.business_domain, suffix) in sql_metric_targets:
                                names.add(suffix)
            else:
                continue
            for name in names:
                dependents[rule.business_domain, _norm_operand(name)].add(target)
                for ref in self._resolve_metric_refs(name, rule, {}):
                    dependents[("ref", ref)].add(target)
        aliases_by_key = defaultdict(set)
        # Expand names before computing the transitive closure. A retry drops
        # conflicting runs, so it must also drop every consumer of their aliases.
        for claim in self.claims:
            rule = claim.statement
            if rule.statement_type not in (
                "formula",
                "definition",
                "filter",
                "boundary",
                "exception",
            ):
                continue
            target = key(claim)
            aliases = {(domain, _norm_operand(name)) for domain, name in _target_keys(rule)}
            if rule.statement_type == "definition":
                pair = re.fullmatch(
                    r"(.+?)(?:又称|也称|别名为?|亦称|也叫|同义词为?)(.+?)[。.]?", rule.assertion
                )
                if pair:
                    names = {
                        (rule.business_domain, _norm_operand(name.strip(' “”"')))
                        for name in pair.groups()
                    }
                    if names & aliases:
                        aliases.update(names)
            if rule.statement_type == "formula" or target in blocked:
                matched_assets = list(
                    self._metric_matches(rule, match_ascii_stem=True, legacy_ungrounded=True)
                )
                for ref in getattr(claim, "other", ()):
                    asset = self.assets.get(ref) if isinstance(ref, str) else ref
                    if asset is not None and hasattr(asset, "ref"):
                        matched_assets.append(asset)
                for asset in matched_assets:
                    aliases.update((rule.business_domain, name) for name in _aliases(asset))
                    ref_key = ("ref", asset.ref)
                    aliases_by_key[target].add(ref_key)
                    aliases_by_key[ref_key].add(target)
            for alias in aliases - {target}:
                aliases_by_key[target].add(alias)
                aliases_by_key[alias].add(target)
        siblings = defaultdict(set)
        for candidate, _, _ in verified:
            owner = key(candidate.claim)
            for sibling in candidate.claims:
                siblings[key(sibling)].add(owner)
                siblings[owner].add(key(sibling))
        for claim in self.claims:
            # Process topics include the evidence of their constituent statements.
            if (
                claim.statement.statement_type == "process"
                and any(tuple(s.model_dump().values()) in unsafe_spans for s in claim.spans())
            ) or any((pair, key(claim)[1]) in shorthand for pair in source_pairs(claim)):
                blocked.setdefault(key(claim), "原文依据存在阻断项")
        external = set(blocked) - direct_targets
        sibling_targets = set()
        queue = list(blocked)
        while queue:
            source = queue.pop()
            # A real dependency takes precedence even if a sibling reached it first.
            external.update(dependents[source] - {source})
            sibling_targets.update(siblings[source] - {source})
            for dependent in dependents[source] | siblings[source] | aliases_by_key[source]:
                if dependent not in blocked:
                    blocked[dependent] = "依赖指标存在阻断项"
                    queue.append(dependent)
        sibling_claim_ids = set()
        for candidate, _, _ in verified:
            members = {key(candidate.claim)} | {key(sibling) for sibling in candidate.claims}
            if members & set(blocked):
                sibling_claim_ids.update(id(sibling) for sibling in candidate.claims)
        for claim in self.claims:
            if key(claim) in blocked:
                self.blocked_targets.add(claim.statement.target)
                if claim.destination not in ("review_blocker", "conflict"):
                    claim.route(
                        "review_blocker", "", blocked[key(claim)], code="DEPENDENCY_BLOCKED"
                    )
                    if key(claim) in direct_targets:
                        claim.dependency_cause = "same_target_collateral"
                    elif id(claim) in sibling_claim_ids:
                        claim.dependency_cause = "verified_sibling"
                    else:
                        claim.dependency_cause = "external_dependency"

    def _resolve_reference(self, claim) -> tuple[ReferenceResolution, str | None, str]:
        # An explicit link may name its destination separately from the frozen target.
        # Every explicit metric_names entry must resolve; never silently drop an absent target.
        explicit = [
            n.strip() for n in claim.statement.metric_names if isinstance(n, str) and n.strip()
        ]
        target = claim.statement.target.strip()
        if explicit:
            hits = {}
            for name in dict.fromkeys(explicit):
                outcome, ref, reason = self._resolve_reference_name(claim, name)
                if outcome != ReferenceResolution.RESOLVED or not ref:
                    return outcome, None, reason
                hits[ref] = reason
            if target and target.casefold() not in {n.casefold() for n in explicit}:
                t_outcome, t_ref, t_reason = self._resolve_reference_name(claim, target)
                if t_outcome == ReferenceResolution.AMBIGUOUS:
                    return t_outcome, None, t_reason
                if t_ref:
                    hits[t_ref] = t_reason
            if len(hits) == 1:
                ref, reason = next(iter(hits.items()))
                return ReferenceResolution.RESOLVED, ref, reason
            return ReferenceResolution.AMBIGUOUS, None, "引用专题不存在或不唯一"
        return self._resolve_reference_name(claim, target)

    def _resolve_reference_name(self, claim, name):
        s = claim.statement
        topic_suffix = "__" + topic_key(s, target=name)
        prefixes = self._domain_prefixes(s.business_domain)
        claim_anchors = [source.anchor for source in claim.sources]

        def topic_domain_ok(asset):
            if not s.business_domain:
                return True
            allowed = {p.casefold() for p in prefixes} | {s.business_domain.strip().casefold()}
            parts = (asset.file_path or "").split("/")
            if len(parts) >= 3 and parts[0] == "knowledge":
                return parts[1].casefold() in allowed
            if asset.ref.startswith("knowledge:") and "__" in asset.ref:
                return asset.ref.split(":", 1)[1].split("__", 1)[0].casefold() in allowed
            return False

        def topic_scope_anchors_ok(asset):
            creators = [
                other
                for other in self.claims
                if other is not claim and other.destination == "topic" and other.ref == asset.ref
            ]
            if not creators:
                return True
            for other in creators:
                for outer in other.sources:
                    if any(
                        outer.anchor.get(k) and inner.get(k) and outer.anchor[k] != inner[k]
                        for inner in claim_anchors
                        for k in ("project_id", "release_id")
                    ):
                        continue
                    return True
            return False

        ref_scope = _norm_scope(s.applicable_scope)
        hits = {
            a.ref
            for a in self.names.get(name.casefold(), [])
            if a.kind == "knowledge"
            and topic_domain_ok(a)
            and topic_scope_anchors_ok(a)
            and (
                a.ref.endswith(topic_suffix)
                or (
                    ref_scope in (None, "全部", "不适用")
                    and not re.fullmatch(r"knowledge:[^:]+__t[0-9a-f]{16,20}", a.ref)
                )
            )
        }
        metric_matches = self._metric_matcher(name, s.business_domain)
        matched_metrics = set()
        for asset in self.assets.values():
            if (
                asset.kind == "knowledge"
                and asset.ref.endswith(topic_suffix)
                and topic_domain_ok(asset)
                and topic_scope_anchors_ok(asset)
            ):
                hits.add(asset.ref)
            if metric_matches(asset):
                asset_scope = _norm_scope(asset_applicable_scope(asset, docs=self.docs))
                if ref_scope in (None, "全部", "不适用"):
                    if asset_scope not in ("全部", "不适用"):
                        continue
                elif asset_scope != ref_scope:
                    continue
                for link in asset.payload.get("knowledge_refs", ()):
                    topic = self.assets.get(link.get("ref")) if isinstance(link, dict) else None
                    if (
                        topic
                        and topic.kind == "knowledge"
                        and topic_domain_ok(topic)
                        and topic_scope_anchors_ok(topic)
                    ):
                        matched_metrics.add(asset.ref)
                        hits.add(topic.ref)
        if len(matched_metrics) > 1:
            return ReferenceResolution.AMBIGUOUS, None, "引用专题不存在或不唯一"
        if len(hits) == 1:
            return ReferenceResolution.RESOLVED, next(iter(hits)), "仅引用已审专题，保留原文依据"
        if hits:
            return ReferenceResolution.AMBIGUOUS, None, "引用专题不存在或不唯一"

        def covers(outer, inner):
            if (
                not outer.get("doc_id")
                or not outer.get("version_id")
                or any(
                    outer.get(key) and inner.get(key) and outer[key] != inner[key]
                    for key in ("project_id", "release_id")
                )
                or outer.get("doc_id") != inner.get("doc_id")
                or outer.get("version_id") != inner.get("version_id")
                or outer.get("start_line") != inner.get("start_line")
                or outer.get("end_line") != inner.get("end_line")
            ):
                return False
            o_left, o_right = outer.get("start_offset"), outer.get("end_offset")
            if o_left is None and o_right is None:
                return True
            i_left, i_right = inner.get("start_offset"), inner.get("end_offset")
            return (
                type(o_left) is int
                and type(o_right) is int
                and type(i_left) is int
                and type(i_right) is int
                and o_left <= i_left < i_right <= o_right
            )

        required = [source.anchor for source in claim.sources]
        settled = {"rule", "topic", "metric", "pending_metrics", "scenario", "reuse"}
        companions = {
            other.ref
            for other in self.claims
            if other is not claim
            and other.statement.statement_type != "reference"
            and other.destination in settled
            and other.ref in self.assets
            and other.statement.business_domain == s.business_domain
            and other.statement.target.strip().casefold() == name.casefold()
            and _norm_scope(other.statement.applicable_scope) == ref_scope
            and required
            and all(any(covers(src.anchor, anchor) for src in other.sources) for anchor in required)
        }
        if len(companions) > 1:
            owners = set()
            for ref in companions:
                asset = self.assets[ref]
                refs = asset.payload.get("concept_refs", ())
                if asset.kind == "concept":
                    owners.add(ref)
                elif (asset.kind == "rule" and len(refs) == 1 and refs[0] in self.assets
                      and self.assets[refs[0]].kind == "concept"):
                    owners.add(refs[0])
                else:
                    break
            else:
                if len(owners) == 1:
                    companions = owners
        if len(companions) == 1:
            return (
                ReferenceResolution.RESOLVED,
                next(iter(companions)),
                "同原文已沉淀为结构化资产，保留外部引用依据",
            )
        if companions:
            return ReferenceResolution.AMBIGUOUS, None, "引用专题不存在或不唯一"
        return ReferenceResolution.ABSENT, None, "引用专题不存在或不唯一"

    def _plan_business(self, variants):
        notes = []
        mappings = []
        references = []
        groups = defaultdict(list)
        definitions = defaultdict(list)
        titled_targets = set()
        for c in self.claims:
            if id(c) in variants:
                continue
            s = c.statement
            if s.statement_type == "skip":
                c.route("skip", "", "已确认跳过，无需生成资产")
            elif s.statement_type == "reference":
                references.append(c)
            elif self.warehouse and explanatory_note(self, c):
                notes.append(c)
            else:
                groups[s.business_domain].append(c)
                if s.statement_type == "definition":
                    target = s.target.casefold()
                    definitions[target].append(s)
                    if any(text.startswith("# ") for text in self._source_excerpts(c)):
                        titled_targets.add(target)
        # Only H1 arbitration may discard a title. Check colliding definitions
        # before grouping by domain, preserving ordinary object disambiguation.
        for claim in self.claims:
            rule = claim.statement
            if (id(claim) in variants
                    or rule.statement_type not in ("filter", "boundary", "exception")
                    or rule.target.casefold() not in titled_targets):
                continue
            competing = [d for d in definitions.get(rule.target.casefold(), ())
                         if overlaps(rule.effective_from, rule.effective_to,
                                     d.effective_from, d.effective_to)]
            same_object = [d for d in competing if d.object.casefold() == rule.object.casefold()]
            if len(same_object) > 1 or (not same_object and len(competing) > 1):
                pool = same_object or competing
                scopes = {d.applicable_scope.casefold() for d in (*pool, rule)
                          if d.applicable_scope not in ("全部", "不适用")}
                if len(scopes) > 1 or any(d.business_domain != rule.business_domain for d in pool):
                    raise PlanBlocker("OWNER_AMBIGUOUS", "目标归属概念不唯一，请核对定义与适用范围")
        for domain, group in groups.items():
            group.sort(
                key=lambda c: (
                    c.statement.statement_type != "process",
                    c.statement.statement_type != "definition",
                    c.statement.target,
                    c.statement.assertion,
                )
            )
            formulas = defaultdict(list)
            for c in group:
                r = c.statement
                if isinstance(r, Rule) and r.statement_type != "formula":
                    self.business(c, mappings)
                elif r.statement_type == "formula":
                    key = r.target.casefold()
                    formulas[key].append(c)
            self.plan_metrics(domain, group, formulas)
            if self.review_blockers:
                return

        if self.review_blockers or any(c.destination == "conflict" for c in self.claims):
            return
        if self.warehouse:
            # Resolve mappings only after all owners and datasets have been staged.
            for claim, owner, concept_ref in mappings:
                self.mapping(claim, owner, concept_ref)
            self._apply_mapping_types(mappings)
            route_processes(self, notes)
            for note in notes:
                if not note.destination:
                    self.business(note, mappings)
        if references:
            self._index_assets(self.docs)
            self._index_names()
            for claim in references:
                outcome, ref, reason = self._resolve_reference(claim)
                if outcome != ReferenceResolution.RESOLVED:
                    message = (
                        "未找到符合来源和适用范围的引用专题"
                        if outcome is ReferenceResolution.ABSENT
                        else "找到多个符合条件的引用目标，请核对归属"
                    )
                    raise PlanBlocker(
                        "DEPENDENCY_AMBIGUOUS", f"引用专题不存在或不唯一（{message}）",
                        reference_resolution=outcome,
                    )
                claim.route("reference", ref, reason)

    def _changes(self):
        if any(not c.destination for c in self.claims):
            raise ValueError("必要陈述未完成分流")
        for path, doc in self.docs.items():
            if (
                path.startswith(("ontology/", "semantic_models/", "knowledge/"))
                and self.before.get(path) != doc
                and (_has_provenance_assignment(doc) or exposes_identifier(
                    doc,
                    self.restricted_identifiers,
                    executable_lines=self._executable_lines.get(path),
                ))
            ):
                raise PlanBlocker("PUBLIC_TEXT_UNSAFE", "公开内容包含受限标识，请核对业务名称")
        return [
            BatchFileChangeInput(
                path,
                "update" if path in self.before else "create",
                **(
                    {"yaml_content": doc["markdown"]}
                    if path.endswith(".md")
                    else {"structured_doc": doc}
                ),
            )
            for path, doc in self.docs.items()
            if self.before.get(path) != doc
        ]
