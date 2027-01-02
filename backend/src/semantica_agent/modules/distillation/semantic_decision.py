"""Pure Stage 2 decisions for live audits and frozen receipt reconstruction."""

import re
from collections import defaultdict
from dataclasses import dataclass, replace
from functools import cache
from itertools import pairwise

import sqlglot
from sqlglot import exp
from sqlglot.tokens import TokenType

from semantica_agent.semantic_audit.binding import (
    _NEGATIVE,
    SemanticClaimView,
    _sql_expression,
    claim_intervals,
    validate_semantic_binding,
)
from semantica_agent.semantic_audit.case_proof import (
    CaseSpec,
    case_markers,
    has_case_fallback_hint,
    parse_case_spec,
    parse_condition_case_branch,
    prove_case_exception_coverage,
    prove_case_fallback_prose,
    valid_fallback_whitespace,
    valid_scalar_branch,
)
from semantica_agent.semantic_audit.contracts import AuditDefect, SemanticAuditResponse
from semantica_agent.semantic_audit.grounding import (
    _INTERVAL,
    extract_calendar_dates,
    extract_plain_numeric_facts,
    structured_defects,
    unwrap_markdown_sql,
)
from semantica_agent.semantic_audit.policy import evaluate_quorum

_SENTENCE_BREAK = re.compile(r"[。！？!?\n]+|\.(?=\s|$)")
_AMBIGUOUS_PERIOD_SUBJECTS = frozenset(
    "it this that each both all everything everyone either rule period scope definition "
    "target policy validity exception condition restriction agreement contract".split()
)
_PEER_PERIOD = re.compile(
    r"(?P<subject>[a-z][\w-]*)\s+(?:applies|runs|is valid|is effective)\s+from\s*",
    re.I,
)


def _only_peer_intervals(source, claims, views, inv_maps):
    """Require positive attribution to a separate subject before ignoring source drift."""
    key = source["id"]
    pairs = _INTERVAL.findall(source["text"])
    if not pairs or not views or not inv_maps or any(key not in m for m in inv_maps.values()):
        return False
    bounds = {date for pair in pairs for date in pair}
    for inventories in inv_maps.values():
        for obligation in inventories[key].obligations:
            fields = (
                (obligation.value_or_operator, obligation.applies_to)
                if obligation.source_span == source["text"]
                else (obligation.source_span, obligation.value_or_operator, obligation.applies_to)
            )
            if obligation.kind == "PERIOD" or any(
                date in field for field in fields if field for date in bounds
            ):
                return False
    # View text includes the structured effective_from and effective_to fields.
    # Any candidate date (source-grounded or fabricated) disables the peer-interval exemption.
    candidate = "\n".join(v.text for v in views).casefold()
    if (
        any(
            getattr(c.rule, "effective_from", None) or getattr(c.rule, "effective_to", None)
            for c in claims
        )
        or extract_calendar_dates(candidate)
        or any(date in candidate for date in bounds)
    ):
        return False
    sentences = [s.strip().casefold() for s in _SENTENCE_BREAK.split(source["text"]) if s.strip()]
    other_sentences = [s for s in sentences if not _INTERVAL.search(s)]
    other_text = "\n".join(other_sentences)
    if any(date in other_text for date in bounds):
        return False
    assertions = [v.assertion.strip(" .。!?！？").casefold() for v in views]
    if not all(a and any(a in s for s in other_sentences) for a in assertions):
        return False
    other_subjects = set(re.findall(r"[\w-]+", other_text))
    claimed = set(re.findall(r"\w+", candidate))
    for claim in claims:
        claimed.update(re.findall(r"\w+", claim.rule.target.casefold()))
    found = 0
    for sentence in sentences:
        for interval in _INTERVAL.finditer(sentence):
            # Bare dates, pronouns, shared subjects and trailing qualifiers are ambiguous.
            peer = _PEER_PERIOD.fullmatch(sentence[: interval.start()])
            if not peer or sentence[interval.end() :].strip():
                return False
            if claimed.intersection(re.findall(r"\w+", sentence)):
                return False
            if peer["subject"] in other_subjects or peer["subject"] in _AMBIGUOUS_PERIOD_SUBJECTS:
                return False
            found += 1
    return found == len(pairs)


def _clean_sql_tokens(text):
    try:
        tokens = sqlglot.tokenize(text, read="doris")
    except sqlglot.errors.TokenError:
        return None
    if any(
        t.comments or t.token_type == TokenType.SEMICOLON or text.startswith("*/", t.start)
        for t in tokens
    ):
        return None
    if any(
        (a.token_type == TokenType.L_PAREN and b.token_type == TokenType.COMMA)
        or (
            a.token_type == TokenType.COMMA
            and b.token_type in (TokenType.COMMA, TokenType.R_PAREN)
        )
        for a, b in pairwise(tokens)
    ):
        return None
    return tokens


def _conditional(text):
    """Recognize one complete searched CASE, optionally inside a single-arg aggregate."""
    if not re.search(r"\bcase\s+when\b", text, re.I):
        return None
    tokens = _clean_sql_tokens(text)
    if not tokens:
        return None
    tree = _sql_expression(text)
    if isinstance(tree, exp.AggFunc):
        # Doris COUNT carries a result-type flag, independent of its arguments.
        allowed = {"this", "big_int"} if isinstance(tree, exp.Count) else {"this"}
        if any(k not in allowed and v not in (None, False, []) for k, v in tree.args.items()):
            return None
        case = tree.this
    else:
        case = tree
    if not isinstance(case, exp.Case) or case.this or len(case.args["ifs"]) != 1:
        return None
    if any(node.comments or isinstance(node, (exp.Alias, exp.Query)) for node in tree.walk()):
        return None
    if len(list(tree.find_all(exp.Case))) != 1:
        return None
    then_expr = case.args["ifs"][0].args.get("true")
    default = case.args.get("default")
    if not (valid_scalar_branch(then_expr) and valid_scalar_branch(default)):
        return None
    markers = case_markers(tokens)
    if not markers:
        return None
    when, then, alternative, end = markers
    predicate = text[when.end + 1 : then.start].strip()
    fallback = text[alternative.end + 1 : end.start].strip()
    default_nums = [n for n in default.find_all(exp.Literal) if n.is_number]
    all_nums = [n for n in tree.find_all(exp.Literal) if n.is_number]
    exclusive_fallback = (
        len(default_nums) == 1
        and len(all_nums) == 1
        and bool(re.fullmatch(r"-?\d+(?:\.\d+)?", fallback))
        and not extract_plain_numeric_facts(text[: alternative.start])
        and not extract_plain_numeric_facts(text[end.end + 1 :])
        and extract_plain_numeric_facts(text) == extract_plain_numeric_facts(fallback)
    )
    if re.fullmatch(r"-?\d+(?:\.\d+)?", fallback):
        fallback_facts = extract_plain_numeric_facts(fallback)
        branch_nums = {
            fact
            for n in case.args["ifs"][0].find_all(exp.Literal)
            if n.is_number
            for fact in extract_plain_numeric_facts(n.sql(dialect="doris"))
        }
        unique_fallback = (
            bool(fallback_facts)
            and not (fallback_facts & branch_nums)
            and not (fallback_facts & extract_plain_numeric_facts(text[: alternative.start]))
            and not (fallback_facts & extract_plain_numeric_facts(text[end.end + 1 :]))
        )
    elif isinstance(default, exp.Null):
        unique_fallback = not any(isinstance(n, exp.Null) for n in case.args["ifs"][0].walk())
    elif isinstance(default, exp.Literal) and default.is_string:
        unique_fallback = not any(
            isinstance(n, exp.Literal) and n.is_string and n.this == default.this
            for n in case.args["ifs"][0].walk()
        )
    else:
        unique_fallback = False
    return (
        predicate,
        case.args["ifs"][0].this.unnest(),
        fallback,
        exclusive_fallback,
        unique_fallback,
        case,
    )


@dataclass(frozen=True)
class _BranchBinding:
    view: SemanticClaimView
    fallback_quantity: str | None = None
    inverted: bool = False
    drift: bool = False
    fallback_exception: str | None = None
    unique_fallback: bool = False
    stripped_numeric_fallback: str | None = None
    then_operand: str | None = None
    excluded_membership: tuple[str, tuple[str, ...]] | None = None
    excluded_operand: str | None = None
    col_name: str = ""
    identifiers: frozenset[str] = frozenset()
    complete_fallback: bool = False
    legacy_else_mismatch: bool = False


def _conjuncts(node):
    node = node.unnest()
    if isinstance(node, exp.And):
        return [*_conjuncts(node.this), *_conjuncts(node.expression)]
    return [node]


def outer_aggregate_kind(sql: str) -> str | None:
    text = unwrap_markdown_sql(sql)
    if not _clean_sql_tokens(text):
        return None
    tree = _sql_expression(text)
    return tree.sql_name().upper() if isinstance(tree, exp.AggFunc) else None


_AGGREGATE_NOUNS = {
    "SUM": ("求和", "汇总", "总和"),
    "COUNT": ("计数", "汇总"),
    "AVG": ("均值", "平均"),
    "MIN": ("最小值",),
    "MAX": ("最大值",),
}
_FALSE_PROSE = r"(?:为假|不成立|未成立|未满足)"
_UNKNOWN_PROSE = r"(?:为)?未知"
_FALLBACK_PROSE = (
    r"(?:(?i:WHEN)\s+)?(?:(?P<subject>\w*?)"
    rf"(?:{_FALSE_PROSE}或{_UNKNOWN_PROSE}|{_UNKNOWN_PROSE}或{_FALSE_PROSE})时"
    r"|不满足(?:上述|该|此)?条件或(?:为)?未知时"
    r"|(?P<label>\w*?)条件(?:未判定为真|不为真|(?P<needs_else>未成立))时)"
)
_FALLBACK_SUBJECTS = frozenset(
    "条件 该条件 上述条件 此条件 判断条件 筛选条件 某条件 该 上述 此 WHEN条件".split()
)


def _clean_label(label):
    return bool(
        re.fullmatch(r"[\u4e00-\u9fff]{2,12}", label)
        and not _NEGATIVE.search(label)
        and not re.search(r"除|且|或|仅|限|大于|小于|等于|高于|低于|超过|为真|为假|反向", label)
    )


def _single_column_name(test):
    columns = {
        (
            (c.catalog or "").casefold(),
            (c.db or "").casefold(),
            (c.table or "").casefold(),
            c.name.casefold(),
        )
        for c in test.find_all(exp.Column)
    }
    return next(iter(columns))[3] if len(columns) == 1 else None


def _grounded_subject(match, test, allowed_subjects):
    subject = match["subject"] or match["label"] or ""
    if (
        not subject
        or subject in _FALLBACK_SUBJECTS
        or (match["label"] and subject + "条件" in _FALLBACK_SUBJECTS)
    ):
        return True
    column = _single_column_name(test)
    return column is not None and (
        column == subject.casefold() or (allowed_subjects == {subject} and _clean_label(subject))
    )


_TAKE_DELIM = re.compile(r"时(?:取|(?P<sum_verb>计入))")
_NUMERIC_FALLBACK = re.compile(r"-?[0-9]+(?:\.[0-9]+)?")
_NOT_TRUE = r"(?:未为真|未判定?为真|不为真)"
_FALSE_AND_NULL = r"(?:包括|含)\s*FALSE\s*和\s*NULL"
_CASE_CONDITION = r"(?i:WHEN|CASE)\s+条件"
_CASE_PREFIX = re.compile(r"(?i:CASE)\s+条件")
_SQL_STRING_LITERAL = re.compile(r"'(?:[^'\\]|\\.|'')*'|\"(?:[^\"\\]|\\.|\"\")*\"")
_SQL_QUOTED_SPAN = re.compile(
    r"'(?:[^'\\]|\\.|'')*'|\"(?:[^\"\\]|\\.|\"\")*\"|`(?:[^`]|``)*`"
)
_EXCLUSION_PROSE_HINT = re.compile(
    r"(?:时|的记录)不计入\s*\S+|的记录不按\s*(?:(?:[\w`]+\.)*`[^`]+`|\S+?)\s*计入"
)
_ROW_SUM_VALUE = r"的?(?:求和项|贡献值?)为\s*(?P<value>-?[0-9]+(?:\.[0-9]+)?)[。.]?"
_ELSE_BRANCH_HINT = re.compile(r"进入\s*(?i:CASE)\s*的\s*(?i:ELSE)\s*分支时", re.S)
_ELSE_BRANCH_SUM = re.compile(
    rf"进入\s*(?i:CASE)\s*的\s*(?i:ELSE)\s*分支时\s*[,，]\s*(?:该记录|该行){_ROW_SUM_VALUE}"
)
_LIST_MATCH_HINT = re.compile(
    rf"(?:当\s*)?`?[A-Za-z_]\w*`?\s*列表匹配条件(?:{_NOT_TRUE}|为假或未知)时",
    re.S,
)
_LIST_MATCH_SUM = re.compile(
    rf"(?:当\s*)?(?P<column>`[A-Za-z_]\w*`|[A-Za-z_]\w*)\s*列表匹配条件(?:{_NOT_TRUE}|为假或未知)"
    rf"时\s*[,，]\s*(?:该记录|该行)(?:对\s*(?:(?P<owner>[^，,。\r\n]+?)\s*)?求和)?{_ROW_SUM_VALUE}"
)
_WHEN_SUM_TRIGGER = (
    rf"(?:(?i:CASE)\s+)?(?i:WHEN)\s+条件(?:不为\s*(?i:TRUE)\s*|{_NOT_TRUE}|为假或未知)时"
)
_IN_SUM_TRIGGER = (
    rf"(?:当\s*)?(?P<column>`[A-Za-z_]\w*`|[A-Za-z_]\w*)\s*的\s*(?i:IN)\s*"
    rf"(?:条件|判[断定])(?:{_NOT_TRUE}|为假或未知)时"
)
_IN_SUM_HINT = (
    rf"(?:当\s*)?`?[A-Za-z_]\w*`?\s*的\s*(?i:IN)\s*"
    rf"(?:条件|判[断定])(?:{_NOT_TRUE}|为假或未知)时"
)
_SUM_TRIGGER_HINT = re.compile(rf"(?:{_WHEN_SUM_TRIGGER}|{_IN_SUM_HINT})", re.S)
_SUM_ITEM = r"(?:对\s*(?:(?P<owner>[^，,。\r\n]+?)\s*)?(?:求和|汇总|总和)的?)?(?:求和项|贡献值?)"
_SUM_NUMBER = r"\s*(?P<value>-?[0-9]+(?:\.[0-9]+)?)[。.]?"
_WHEN_SUM = re.compile(
    rf"{_WHEN_SUM_TRIGGER}\s*[,，]\s*(?:(?i:ELSE)\s+|(?:该记录|该行|记录)?{_SUM_ITEM}(?:为|取)){_SUM_NUMBER}"
)
_IN_SUM = re.compile(rf"{_IN_SUM_TRIGGER}\s*[,，]\s*(?:该记录|该行|记录){_SUM_ITEM}为{_SUM_NUMBER}")


def _authorized_sum_owner(raw_owner, target, object_name, allowed_subjects) -> bool:
    owner = (raw_owner or "").strip()
    return (
        "；" not in owner
        and (not owner or owner in (target, object_name) or owner in allowed_subjects)
    )
_SUM_FALLBACK = re.compile(
    rf"(?:{_CASE_CONDITION}(?:{_NOT_TRUE}|为假或未知)"
    rf"|(?P<column>.+?)\s*的\s*(?i:IN)\s*判[断定]"
    rf"(?:{_NOT_TRUE}|未返回\s*TRUE\s*(?:（{_FALSE_AND_NULL}）|\({_FALSE_AND_NULL}\))))"
    r"时\s*(?:[,，]\s*(?:(?:包括|含)(?:条件)?(?:为假或未知|为未知或假)时\s*[,，]\s*)?)?"
    r"(?P<action>.+)",
    re.S,
)
_NON_TRUE = re.compile(
    r"(?:当\s*|(?i:WHEN)\s+)(.+?)\s*(?:未判定?为真|不为真|未成立或为未知)时\s*[,，]\s*(.+)"
)
_OUTCOME = (
    r"(?i:FALSE\s*(?:或|OR|/)\s*UNKNOWN|UNKNOWN\s*(?:或|OR|/)\s*FALSE|(?P<single>FALSE|UNKNOWN))"
    r"\s*(?:时\s*[,，]?|->|→|=>)\s*"
)


def _parse_take(item: str) -> tuple[str, str, bool] | None:
    stripped = item.strip()
    if not stripped:
        return None
    # Mask quoted SQL spans with non-whitespace placeholders of identical length
    # so quoted verbs never split and adjacent quoted expressions stay intact.
    masked = _SQL_QUOTED_SPAN.sub(lambda m: "Q" * len(m[0]), stripped)
    matches = list(_TAKE_DELIM.finditer(masked))
    if len(matches) != 1:
        return None
    match = matches[0]
    raw_test = re.sub(r"^当\s*", "", stripped[: match.start()].strip())
    operand = stripped[match.end() :].strip()
    if not raw_test or not operand:
        return None
    return raw_test, operand, bool(match["sum_verb"])


def _paired_ascii_semicolon_forbidden(item: str, note: str, exclusion: str) -> bool:
    if ";" not in item:
        return False
    masked = _SQL_QUOTED_SPAN.sub(lambda m: " " * len(m[0]), item)
    if ";" not in masked:
        return False
    return bool(
        "时不计入" in exclusion
        or "逐行贡献" in note
        or re.search(r"(?:包括|含)(?:条件)?(?:为假或未知|为未知或假)时", note)
        or _NON_TRUE.fullmatch(note)
    )


def _fallback_annotation(item, predicate, fallback, test, **context):
    return _fallback_coverage(item, predicate, fallback, test, **context) == "complete"


def _fallback_coverage(item, predicate, fallback, test, **context):
    return prove_case_fallback(item, predicate, fallback, test, **context)


def prove_case_fallback(
    item,
    predicate,
    fallback,
    test,
    *,
    target="",
    object_name="",
    agg_kind=None,
    allowed_subjects=frozenset(),
    allow_named_column=False,
    allow_case_wording=False,
    spec: CaseSpec | None = None,
) -> str | None:
    """Prove an entire annotation against one parsed CASE, including SQL UNKNOWN."""
    value = re.escape(fallback)
    quoted = re.fullmatch(r"'(?:[^'\\]|\\.|'')*'", fallback)
    if not quoted and not re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?|(?i:NULL)", fallback):
        return None
    outside = item.replace(fallback, " ") if quoted else item
    if (
        not valid_fallback_whitespace(item)
        or re.search(r"/\*|\*/|--|#|;", outside)
        or _clean_sql_tokens(item) is None
    ):
        return None
    item = item.strip()
    if not allow_case_wording and _CASE_PREFIX.match(item):
        return None
    clause = rf"(?i:ELSE)\s+{value}"
    if re.fullmatch(clause, item) or re.fullmatch(
        rf"{_CASE_CONDITION}{_NOT_TRUE}时\s*[,，]\s*{clause}。?", item
    ):
        return "complete"
    # The caller has isolated one searched WHEN. A named IN must describe
    # the entire test, never an operand of NOT or a compound predicate.
    if branch := _ELSE_BRANCH_SUM.fullmatch(item):
        if allow_case_wording and agg_kind == "SUM" and branch["value"] == fallback:
            return "complete"
        return None
    # Keep legacy WHEN proofs available to callers without the new opt-in.
    if allow_case_wording and (branch := _WHEN_SUM.fullmatch(item)):
        if (
            agg_kind == "SUM"
            and branch["value"] == fallback
            and _authorized_sum_owner(branch["owner"], target, object_name, allowed_subjects)
        ):
            return "complete"
        if re.match(r"(?i:CASE\s+WHEN)\b", item) or re.search(r"不为\s*(?i:TRUE)", item):
            return None
    if membership := _IN_SUM.fullmatch(item) or _LIST_MATCH_SUM.fullmatch(item):
        if (
            allow_named_column
            and agg_kind == "SUM"
            and isinstance(test, exp.In)
            and bool(test.expressions)
            and not test.args.get("query")
            and not test.args.get("unnest")
            and isinstance(test.this, exp.Column)
            and not test.this.is_star
            and membership["column"].strip("`").casefold() == _single_column_name(test)
            and membership["value"] == fallback
            and _authorized_sum_owner(membership["owner"], target, object_name, allowed_subjects)
        ):
            return "complete"
        return None
    sum_action = rf"(?:该行)?(?:以|按)\s*{value}\s*计入求和"
    annotation = _SUM_FALLBACK.fullmatch(item)
    if annotation and agg_kind == "SUM" and not quoted and fallback.upper() != "NULL":
        if annotation["column"] is not None and not (
            allow_named_column
            and isinstance(test, exp.In)
            and isinstance(test.this, exp.Column)
            and not test.this.is_star
            and annotation["column"] == test.this.sql(dialect="doris")
        ):
            return None
        if re.fullmatch(
            rf"(?:{sum_action}|"
            rf"(?:(?:该行的)?求和项|(?:单行|逐行)贡献|(?:该记录对求和的)?贡献值?)为\s*{value})"
            rf"\s*(?:（{clause}）|\({clause}\))?。?",
            annotation["action"],
        ):
            return "complete"
    explicit = _NON_TRUE.fullmatch(item)
    if (
        explicit
        and _matches_sql_expression(explicit[1], test)
        and (spec is None or spec.matches_predicate(explicit[1]))
    ):
        if re.fullmatch(rf"(?i:ELSE)\s+{value}。?", explicit[2]):
            return "complete"
        if (
            agg_kind == "SUM"
            and not quoted
            and fallback.upper() != "NULL"
            and re.fullmatch(rf"(?:该行对求和的贡献为\s*{value}|{sum_action})\s*。?", explicit[2])
        ):
            return "complete"
        return None
    outcome = (
        rf"(?:(?:(?i:WHEN)\s+)?{re.escape(predicate)}\s*(?:的(?P<pred_word>谓词)?结果为|IS)\s*)?"
        rf"{_OUTCOME}"
    )
    match = re.match(rf"(?:(?P<outcome>{outcome})|(?:{_FALLBACK_PROSE}|否则)\s*[,，]?\s*)", item)
    if not match or not _grounded_subject(match, test, allowed_subjects):
        return None
    result = item[match.end() :]
    # 未成立 alone says nothing about UNKNOWN. Only the matching ELSE
    # clause can complete this trigger, and the action must prove its own value.
    if match["needs_else"]:
        if (
            agg_kind == "SUM"
            and not quoted
            and fallback.upper() != "NULL"
            and re.fullmatch(
                rf"每行以\s*{value}\s*参与求和\s*(?:（{clause}）|\({clause}\)|[,，]\s*{clause})。?",
                result,
            )
        ):
            return "complete"
        return None
    coverage = "partial" if match["single"] else "complete"
    if match["outcome"] and re.fullmatch(rf"(?:(?i:ELSE)\s+)?{value}", result):
        return coverage
    if coverage == "complete":
        # A parenthesized ELSE may only repeat the same typed literal. The
        # preceding action still has to prove its own value and ownership.
        result = re.sub(
            rf"(?:（(?i:ELSE)\s+{value}）|\((?i:ELSE)\s+{value}\))。?$", "", result
        ).rstrip()
    if re.fullmatch(rf"(?:该记录|该行)?(?:取值为|取|计为|记为|返回)\s*{value}\s*。?", result):
        return coverage
    # COUNT(ELSE 0) still increments the count. Gate every contribution form,
    # including outcome shorthand, separately from literal branch returns.
    if agg_kind not in (None, "SUM"):
        return None
    if match["pred_word"] and (agg_kind != "SUM" or quoted or fallback.upper() == "NULL"):
        return None
    if match["outcome"] and re.fullmatch(rf"(?:该行)?贡献\s*{value}", result):
        return coverage
    prose = re.fullmatch(
        rf"(?:(?:该记录|该行)的?|(?:该记录|该行)?对(?P<owner>.+?)的)贡献(?:为|取|计为|记为)"
        rf"\s*{value}\s*。?",
        result,
    )
    if not prose:
        return None
    if prose["owner"] is not None:
        if any(noun in prose["owner"] for noun in _AGGREGATE_NOUNS["SUM"]) and (
            agg_kind != "SUM" or quoted or fallback.upper() == "NULL"
        ):
            return None
        if not any(
            prose["owner"] == owner + noun
            for owner in ("", target or "", object_name or "")
            for noun in ("", *_AGGREGATE_NOUNS.get(agg_kind, ()))
            if owner or noun
        ):
            return None
    return coverage


def _has_then(text):
    if not re.search(r"\bTHEN\b", text, re.I):
        return False
    try:
        return any(t.token_type == TokenType.THEN for t in sqlglot.tokenize(text, read="doris"))
    except sqlglot.errors.TokenError:
        return False


def _condition_else_evidence(
    conditions, test, fallback, case, spec: CaseSpec | None, agg_kind
) -> bool | None:
    """Return None for inconsistent conditions, otherwise whether they prove an ELSE."""
    explicit_else = False
    parsed = []
    for item in conditions:
        if not _clean_sql_tokens(item):
            return None
        if _has_then(item):
            branch = parse_condition_case_branch(item, default_else=fallback)
            if branch is None:
                return None
            if spec is not None:
                if not branch.matches(spec):
                    return None
                explicit_else |= branch.explicit_else
            elif branch.explicit_else or branch.case_sql != case.sql(dialect="doris"):
                return None
            parsed.append(test)
            continue
        if spec is not None and spec.matches_predicate(item):
            parsed.append(test)
            continue
        take = _parse_take(item)
        if take:
            take_test, take_operand, is_sum_verb = take
            if (
                (is_sum_verb and (agg_kind != "SUM" or not _NUMERIC_FALLBACK.fullmatch(fallback)))
                or not valid_fallback_whitespace(item)
                or not _matches_sql_expression(take_test, test)
                or (spec is not None and not spec.matches_predicate(take_test))
                or not _matches_sql_expression(take_operand, case.args["ifs"][0].args["true"])
            ):
                return None
            parsed.append(test)
            continue
        expr = _sql_expression(item)
        if expr is not None:
            if spec is not None or any(node.comments for node in expr.walk()):
                return None
            parsed.append(expr.unnest())
            continue
        return None
    if all(expr == test and expr.sql() == test.sql() for expr in parsed):
        return explicit_else
    expected = _conjuncts(test)
    actual = [part for expr in parsed for part in _conjuncts(expr)]
    if len(expected) > 1 and sorted(map(repr, actual)) == sorted(map(repr, expected)):
        return explicit_else
    return None


def _looks_like_fallback(item):
    return re.match(
        rf"(?:{_FALLBACK_PROSE}|否则|\w*条件(?:不为真|为假|未成立|不成立)时|ELSE\b|"
        rf"(?:.+?(?:的(?:谓词)?结果为|IS)\s*)?{_OUTCOME})",
        item.strip(),
        re.I | re.S,
    )


def _matches_sql_expression(text, expected):
    if expected is None or not _clean_sql_tokens(text):
        return False
    parsed = _sql_expression(text)
    if parsed is None or any(
        node.comments or isinstance(node, (exp.Alias, exp.Query)) for node in parsed.walk()
    ):
        return False
    parsed_u = parsed.unnest()
    expected_u = expected.unnest()
    return parsed_u == expected_u and parsed_u.sql() == expected_u.sql()


def prove_case_complementary_prose(
    item, inverse_expr, then_expr, fallback, *, agg_kind=None
) -> bool:
    """Prove a FALSE-only exclusion for the exact additive THEN operand."""
    if agg_kind not in (None, "SUM") or not isinstance(then_expr, exp.Column):
        return False
    if then_expr.is_star or any(node.comments for node in then_expr.walk()):
        return False
    operand = re.escape(then_expr.sql(dialect="doris"))
    match = re.fullmatch(
        rf"(.+?)\s*(?:时不计入\s*{operand}|的记录(?:不计入\s*{operand}|不按\s*{operand}\s*计入)"
        r"(?:\s*[,，]\s*其贡献值?为\s*(?P<value>-?[0-9]+(?:\.[0-9]+)?))?[。.]?)",
        item.strip(),
        re.S,
    )
    if not match or not _matches_sql_expression(match[1], inverse_expr):
        return False
    if match["value"] is not None:
        return agg_kind == "SUM" and match["value"] == fallback
    return fallback == "0"


def _exception_clauses(item):
    if ";" not in item and "；" not in item:
        return (item,)
    # Keep source offsets intact while protecting Doris literals and quoted identifiers.
    masked = _SQL_QUOTED_SPAN.sub(lambda m: " " * len(m[0]), item)
    separators = list(re.finditer(r"[;；]", masked))
    if not separators:
        return (item,)
    if len(separators) != 1:
        return ()
    split = separators[0].start()
    left, right = item[:split].strip(), item[split + 1 :].strip()
    return (left, right) if left and right else ()


def _multi_when_fallback_hint(item) -> bool:
    stripped = item.strip()
    masked = _SQL_STRING_LITERAL.sub("''", item)
    masked_stripped = masked.strip()
    return bool(
        _looks_like_fallback(item)
        or has_case_fallback_hint(masked)
        or _SUM_TRIGGER_HINT.match(masked_stripped)
        or _ELSE_BRANCH_HINT.match(masked_stripped)
        or _LIST_MATCH_HINT.match(masked_stripped)
        or _SUM_FALLBACK.fullmatch(stripped)
        or _NON_TRUE.fullmatch(stripped)
        or _EXCLUSION_PROSE_HINT.search(masked)
        or _parse_take(item) is not None
    )


def _literal_in_membership(node) -> bool:
    return (
        isinstance(node, exp.In)
        and isinstance(node.this, exp.Column)
        and not node.this.is_star
        and bool(node.expressions)
        and not node.args.get("query")
        and not node.args.get("unnest")
        and all(isinstance(member, exp.Literal) for member in node.expressions)
    )


def _conditional_view(text, claim, allowed_subjects=frozenset()):
    """Keep branch metadata local to the validator. Never modify the frozen claim."""
    unchanged = _BranchBinding(claim)
    if claim.statement_type != "formula":
        return unchanged
    raw_text = text
    text = unwrap_markdown_sql(raw_text)
    branch = _conditional(text)
    if not branch:
        if re.search(r"\bcase\b", _SQL_STRING_LITERAL.sub("''", text), re.I) and any(
            _multi_when_fallback_hint(e) for e in (*claim.exceptions, *claim.conditions)
        ):
            return _BranchBinding(claim, drift=True)
        return unchanged
    if not (
        valid_fallback_whitespace(raw_text)
        and valid_fallback_whitespace(claim.assertion)
        and valid_fallback_whitespace(claim.formula)
    ):
        return _BranchBinding(claim, drift=True, inverted=True)
    predicate, test, fallback, exclusive_fallback, unique_fallback, case = branch
    exact = (
        unwrap_markdown_sql(claim.assertion) == text and unwrap_markdown_sql(claim.formula) == text
    )
    negated = isinstance(test, (exp.Not, exp.NEQ))
    if not exact:
        return _BranchBinding(claim, drift=True, inverted=True)

    agg_kind = outer_aggregate_kind(text)
    spec = parse_case_spec(text)

    def coverage_of(item):
        if spec is not None and prove_case_fallback_prose(spec, item):
            return "complete"
        return prove_case_fallback(
            item,
            predicate,
            fallback,
            test,
            target=claim.target,
            object_name=claim.object_name,
            agg_kind=agg_kind,
            allowed_subjects=allowed_subjects,
            allow_named_column=True,
            allow_case_wording=True,
            spec=spec,
        )

    conditions = tuple(c for c in claim.conditions if coverage_of(c) != "complete")
    explicit_else = _condition_else_evidence(conditions, test, fallback, case, spec, agg_kind)
    if (claim.conditions and not conditions) or explicit_else is None:
        return _BranchBinding(claim, drift=True, inverted=True)
    inverse = None
    if isinstance(test, exp.Not):
        inverse = test.this.unnest()
    elif isinstance(test, exp.NEQ):
        inverse = exp.EQ(this=test.this.copy(), expression=test.expression.copy())
    elif isinstance(test, (exp.In, exp.EQ)):
        inverse = exp.Not(this=test.copy())
    then = case.args["ifs"][0].args["true"]

    def paired_exclusion(clause):
        if (
            agg_kind != "SUM"
            or fallback != "0"
            or isinstance(test, exp.In)
            or not _literal_in_membership(inverse)
        ):
            return False
        if prove_case_complementary_prose(clause, inverse, then, fallback, agg_kind=agg_kind):
            return True
        match = re.fullmatch(r"(.+?)\s*的记录不计入\s*(.+?)[。.]?", clause, re.S)
        return bool(
            match
            and (match[2] in (claim.target, claim.object_name) or match[2] in allowed_subjects)
            and _matches_sql_expression(match[1], inverse)
        )

    fallbacks = complements = 0
    for item in claim.exceptions:
        clauses = _exception_clauses(item)
        if len(clauses) != 1:
            if not clauses or not valid_fallback_whitespace(item) or not any(
                not _paired_ascii_semicolon_forbidden(item, note, exclusion)
                and coverage_of(note) == "complete"
                and paired_exclusion(exclusion)
                for note, exclusion in (clauses, clauses[::-1])
            ):
                return _BranchBinding(claim, drift=True, inverted=True)
            complements += 1
            fallbacks += 1
            continue
        coverage = coverage_of(item)
        if coverage == "partial":
            # A one-sided annotation cannot discharge an excluded-member obligation.
            return _BranchBinding(replace(claim, exceptions=()), drift=True, inverted=True)
        if coverage:
            fallbacks += 1
            continue
        # An exact COALESCE repetition may accompany the WHEN condition (Wave 18).
        # It proves neither a literal fallback nor an excluded-member obligation.
        default = case.args["default"]
        if (
            conditions
            and len(claim.exceptions) == 1
            and item.strip() == f"ELSE {fallback}"
            and isinstance(default, exp.Coalesce)
            and isinstance(default.this, exp.Column)
            and len(default.expressions) == 1
            and default.expressions[0].is_string
        ):
            continue
        # A complementary predicate describes FALSE only. UNKNOWN still takes ELSE.
        if prove_case_complementary_prose(item, inverse, then, fallback, agg_kind=agg_kind):
            complements += 1
            continue
        expression = item.strip()
        if (
            not negated
            and conditions == claim.conditions
            and len(claim.exceptions) == 1
            and re.fullmatch(r"(?i:else)\s+-?\d+(?:\.\d+)?", expression)
        ):
            return _BranchBinding(claim, drift=True, inverted=True, legacy_else_mismatch=True)
        if spec is not None and prove_case_exception_coverage(
            spec, item, condition_has_explicit_else=explicit_else
        ):
            fallbacks += 1
        elif not _matches_sql_expression(expression, inverse):
            return _BranchBinding(claim, drift=True, inverted=True)
        complements += 1
    # Only complete annotations were stripped from conditions. A repeat in
    # exceptions describes the same ELSE, even when an exclusion is present.
    complete_fallback = fallbacks > 0 or len(conditions) < len(claim.conditions)
    if complements > 1 or (complements and not complete_fallback):
        return _BranchBinding(claim, drift=True, inverted=True)
    has_then = any(
        _has_then(c) or _parse_take(c) is not None
        for c in conditions
    )
    then_operand = then.sql(dialect="doris") if has_then else None
    if spec is not None and not has_then and conditions:
        conditions = (predicate,)
    view = replace(
        claim, conditions=conditions, exceptions=(predicate,) if complements and negated else ()
    )
    excluded_membership = None
    col_name = ""
    identifiers = frozenset()
    if _literal_in_membership(inverse):
        col_name = inverse.this.name
        identifiers = frozenset(i.name.casefold() for i in case.find_all(exp.Identifier))
        excluded_membership = (
            predicate,
            tuple(member.sql(dialect="doris") for member in inverse.expressions),
        )
    return _BranchBinding(
        view,
        fallback if complements and exclusive_fallback else None,
        excluded_membership=excluded_membership,
        excluded_operand=then.sql(dialect="doris") if isinstance(then, exp.Column) else None,
        col_name=col_name,
        identifiers=identifiers,
        complete_fallback=complete_fallback,
        fallback_exception=(
            fallback if conditions and complete_fallback and fallbacks <= 1 else None
        ),
        unique_fallback=unique_fallback,
        stripped_numeric_fallback=(
            fallback
            if complete_fallback and re.fullmatch(r"-?\d+(?:\.\d+)?", fallback)
            else None
        ),
        then_operand=then_operand,
    )


_SQL_KEYWORDS = frozenset(
    {
        "case", "when", "then", "else", "end", "and", "or", "not", "in", "is",
        "null", "sum", "count", "avg", "min", "max", "distinct", "as",
    }
)


def _applies_to_compatible(applies_to, claim, source_text) -> bool:
    scope = (applies_to or "").strip()
    if not scope:
        return True
    folded = scope.casefold()
    primary_owner = (claim.target or "").strip().casefold()
    if primary_owner:
        if primary_owner in folded:
            return True
    else:
        obj_owner = (claim.object_name or "").strip().casefold()
        if obj_owner and obj_owner in folded:
            return True
    idents = {
        tok.casefold()
        for tok in re.findall(r"[A-Za-z_]\w*", source_text)
        if tok.casefold() not in _SQL_KEYWORDS and len(tok) >= 2
    }
    if any(re.search(rf"(?<!\w){re.escape(ident)}(?!\w)", folded) for ident in idents):
        return True
    if primary_owner or (claim.object_name or "").strip():
        return False
    return bool(re.search(r"(?i:\belse\b|\botherwise\b)|否则", scope))


def _matches_fallback(value, fallback, *, unique_fallback, applies_to, claim, source_text):
    # Require unambiguous branch attribution, preserved SQL literal types, and
    # compatible ownership before validating against the original exception view.
    if not _applies_to_compatible(applies_to, claim, source_text):
        return False
    raw = (value or "").strip()
    if not raw:
        return False
    stripped = re.sub(
        r"^(?:(?:else|otherwise)\s+(?:(?:return|use|take)\s+)?|否则\s*(?:取值为|取|为|返回)?\s*)",
        "",
        raw,
        flags=re.I,
    )
    explicit_prefix = stripped != raw
    if not explicit_prefix and not unique_fallback:
        return False
    if fallback.startswith("'") and fallback.endswith("'"):
        if stripped == fallback:
            return True
        if stripped.casefold() == "null":
            return False
        inner = fallback[1:-1]
        if inner.casefold() == "null":
            return False
        return bool(
            explicit_prefix
            and re.fullmatch(r"[^\W\d]\w*", inner)
            and stripped.casefold() == inner.casefold()
        )
    if fallback.casefold() == "null":
        return stripped.casefold() == "null"
    number = r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)"
    if re.fullmatch(number, fallback):
        return bool(
            re.fullmatch(number, stripped)
            and extract_plain_numeric_facts(stripped) == extract_plain_numeric_facts(fallback)
        )
    return stripped == fallback


_RESERVED_MEMBERS = _SQL_KEYWORDS | {
    "true",
    "false",
    "unknown",
    "select",
    "from",
    "where",
    "order",
    "group",
    "by",
    "having",
    "limit",
    "offset",
    "distinct",
    "exists",
    "asc",
    "desc",
    "union",
    "intersect",
    "except",
    "join",
    "inner",
    "left",
    "right",
    "full",
    "outer",
    "cross",
    "on",
    "using",
    "as",
    "cast",
    "over",
    "partition",
}


def _is_plain_identifier_token(target: str) -> bool:
    try:
        tokens = sqlglot.tokenize(target, read="doris")
    except sqlglot.errors.TokenError:
        return False
    return len(tokens) == 1 and tokens[0].token_type == TokenType.VAR


def _matches_membership(target, predicate, members, identifiers):
    if target == predicate or target in members:
        return True
    # Inventories may name a single string member without its SQL quotes.
    if (
        re.fullmatch(r"[^\W\d]\w*", target)
        and target.casefold() not in _RESERVED_MEMBERS
        and target.casefold() not in identifiers
        and _is_plain_identifier_token(target)
        and f"'{target}'" in members
    ):
        return True
    complete = r"\s*,\s*".join(map(re.escape, members))
    return bool(re.fullmatch(rf"(?:{complete}|\(\s*{complete}\s*\))", target))


def _owns_excluded_list(scope, value, members, branch, claim, peers):
    # The full-span CASE proves the operand even for predicate-only conditions.
    if not claim.target or not branch.excluded_operand or not branch.col_name:
        return False
    if any(peer is not claim and peer.statement_type == "formula" for peer in peers):
        return False
    operand = re.escape(branch.excluded_operand)
    match = re.fullmatch(
        rf"{re.escape(claim.target)}中(?:不[计纳]入\s*{operand}|排除于\s*{operand}\s*之外)"
        r"\s*的([\u4e00-\u9fff]{0,6}(?:类型|类别|分类|状态|渠道|维度|字段|代码|编码|标识|"
        r"枚举值?|取值|选项|分组|标签|属性|项|值)[\u4e00-\u9fff]{0,1})",
        scope,
    )
    if (
        not match
        or len(match[1]) > 8
        or re.search(
            r"[和与或及跟暨并另含且的中不]|排除|计入|纳入|归属|属于|包含|包括|指标|规则",
            match[1],
        )
    ):
        return False
    return bool(re.fullmatch(r"\s*,\s*".join(map(re.escape, members)), value))


def _inventory_labels(scope, claim):
    # Remove only a known owner and a grammatical connector, never arbitrary prefixes.
    for match in re.finditer(r"[\u4e00-\u9fff]+?(?=条件)", scope or ""):
        label = match[0]
        for owner in (claim.target, claim.object_name):
            if owner and label != owner and label.startswith(owner):
                label = re.sub(r"^(?:计算中|在|的|中)", "", label[len(owner) :])
                break
        if _clean_label(label):
            yield label


def _validate_binding(
    obl,
    linked,
    anchor,
    peers,
    conditional_view,
    *,
    source_text=None,
    same_claim=(),
    companion=(),
    allowed_subjects=frozenset(),
):
    full_text = source_text if source_text is not None else anchor.text
    operand_scope = (
        (obl.kind == "EXCEPTION" or obl.polarity == "EXCLUDED")
        and re.search(r"中(?:不[计纳]入|排除于).+的", obl.applies_to or "")
        and re.search(r"\bCASE\s+WHEN\b", full_text, re.I)
        and any(item.statement_type == "formula" for item in linked)
    )
    if len(linked) != 1:
        bound = validate_semantic_binding(obl, linked, anchor, related_claims=peers)
        if operand_scope and not any(d.code == "EXCEPTION_OMISSION" for d in bound):
            bound.append(
                AuditDefect(code="EXCEPTION_OMISSION", severity="SUBSTANTIVE", quote=anchor.text)
            )
        return bound
    claim = linked[0]
    full_span = anchor.text == obl.source_span and full_text == anchor.text
    if claim.statement_type != "formula":
        return validate_semantic_binding(
            obl, linked, anchor, related_claims=peers, same_claim=same_claim, companion=companion
        )
    branch = conditional_view(full_text, claim, allowed_subjects)
    proved_membership = (
        full_span
        and not branch.drift
        and not branch.inverted
        and branch.complete_fallback
        and branch.unique_fallback
        and branch.fallback_exception is not None
        and branch.excluded_membership
    )
    if operand_scope and not branch.drift and not (
        proved_membership
        and _owns_excluded_list(
            obl.applies_to.strip(),
            (obl.value_or_operator or "").strip(),
            branch.excluded_membership[1],
            branch,
            claim,
            peers,
        )
    ):
        return [AuditDefect(code="EXCEPTION_OMISSION", severity="SUBSTANTIVE", quote=anchor.text)]
    if not full_span:
        if obl.kind != "EXCEPTION":
            # Preserve an independently proved partial-span defect on replay.
            local = validate_semantic_binding(obl, linked, anchor, related_claims=peers)
            if local or not branch.drift:
                return local
        if (
            branch.fallback_exception is not None
            and not branch.drift
            and not branch.inverted
            and re.fullmatch(
                r"(?i:else)\s+" + re.escape(branch.fallback_exception),
                (obl.source_span or "").strip(),
            )
            and _matches_fallback(
                obl.value_or_operator,
                branch.fallback_exception,
                unique_fallback=branch.unique_fallback,
                applies_to=getattr(obl, "applies_to", ""),
                claim=claim,
                source_text=full_text,
            )
        ):
            fallback_view = replace(branch.view, exceptions=(f"ELSE {branch.fallback_exception}",))
            return validate_semantic_binding(obl, [fallback_view], anchor, related_claims=peers)
        target_view = [branch.view] if (branch.view is not claim or branch.drift) else linked
        bound = validate_semantic_binding(obl, target_view, anchor, related_claims=peers)
        if branch.drift and not any(d.code == "FORMULA_OR_UNIT_DRIFT" for d in bound):
            bound.append(
                AuditDefect(code="FORMULA_OR_UNIT_DRIFT", severity="SUBSTANTIVE", quote=anchor.text)
            )
        if (
            branch.inverted
            and obl.polarity in {"REQUIRED", "NEUTRAL"}
            and not any(d.code == "NEGATION_INVERSION" for d in bound)
        ):
            bound.append(
                AuditDefect(code="NEGATION_INVERSION", severity="SUBSTANTIVE", quote=anchor.text)
            )
        if (
            branch.inverted
            and obl.polarity == "EXCLUDED"
            and any(re.match(r"(?i:else)\b", e.strip()) for e in claim.exceptions)
            and not any(d.code == "FORMULA_OR_UNIT_DRIFT" for d in bound)
        ):
            bound.append(
                AuditDefect(code="FORMULA_OR_UNIT_DRIFT", severity="SUBSTANTIVE", quote=anchor.text)
            )
        return bound
    if (
        obl.kind == "EXCEPTION"
        and branch.fallback_exception is not None
        and not branch.drift
        and not branch.inverted
        and _matches_fallback(
            obl.value_or_operator,
            branch.fallback_exception,
            unique_fallback=branch.unique_fallback,
            applies_to=getattr(obl, "applies_to", ""),
            claim=claim,
            source_text=full_text,
        )
    ):
        fallback_view = replace(branch.view, exceptions=(f"ELSE {branch.fallback_exception}",))
        return validate_semantic_binding(obl, [fallback_view], anchor, related_claims=peers)
    if (
        obl.polarity == "EXCLUDED"
        and obl.kind in {"NEGATION", "FILTER", "EXCEPTION"}
        and proved_membership
    ):
        predicate, members = branch.excluded_membership
        target = (obl.value_or_operator or "").strip()
        applies_to = (obl.applies_to or "").strip()
        owned = (
            not applies_to
            or operand_scope
            or applies_to in {branch.col_name, predicate, claim.target, claim.object_name}
            or any(
                owner
                and applies_to.startswith(f"{owner}的")
                and bool(re.fullmatch(r"[\u4e00-\u9fff]+", applies_to[len(owner) + 1 :]))
                for owner in (claim.target, branch.col_name)
            )
        )
        if owned and _matches_membership(target, predicate, members, branch.identifiers):
            view = replace(branch.view, exceptions=(predicate, f"ELSE {branch.fallback_exception}"))
            return validate_semantic_binding(obl, [view], anchor, related_claims=peers)
    bound = validate_semantic_binding(obl, [branch.view], anchor, related_claims=peers)
    if (
        branch.stripped_numeric_fallback
        and branch.unique_fallback
        and not branch.drift
        and not branch.inverted
        and obl.kind == "CONDITION"
        and obl.polarity != "EXCLUDED"
        and [d.code for d in bound] == ["FORMULA_OR_UNIT_DRIFT"]
        and (literal := (obl.value_or_operator or "").strip())
        and not extract_plain_numeric_facts(literal)
        and (
            (branch.then_operand is not None and literal == branch.then_operand)
            or any(literal == condition.strip() for condition in branch.view.conditions)
        )
    ):
        # A non-numeric condition is checked against all quantities in the source.
        # Restore only the unique, annotated fallback while keeping the proved branch intact.
        view = replace(
            branch.view,
            conditions=(*branch.view.conditions, f"ELSE {branch.stripped_numeric_fallback}"),
        )
        return validate_semantic_binding(obl, [view], anchor, related_claims=peers)
    if (
        branch.fallback_quantity
        and not branch.drift
        and not branch.inverted
        and obl.polarity == "EXCLUDED"
        and not extract_plain_numeric_facts(obl.value_or_operator or "")
        and [d.code for d in bound] == ["FORMULA_OR_UNIT_DRIFT"]
    ):
        # Retry only the missing result quantity. All constraint, formula and
        # comparison checks must still pass.
        view = replace(
            branch.view, exceptions=(*branch.view.exceptions, f"ELSE {branch.fallback_quantity}")
        )
        return validate_semantic_binding(obl, [view], anchor, related_claims=peers)
    # A standalone mismatched ELSE historically produced inversion alone on ordinary facts.
    if (
        branch.drift
        and not (branch.legacy_else_mismatch and obl.kind == "FACT" and obl.polarity == "REQUIRED")
        and not any(d.code == "FORMULA_OR_UNIT_DRIFT" for d in bound)
    ):
        bound.append(
            AuditDefect(code="FORMULA_OR_UNIT_DRIFT", severity="SUBSTANTIVE", quote=anchor.text)
        )
    if (
        branch.inverted
        and obl.kind == "EXCEPTION"
        and obl.polarity == "EXCLUDED"
        and any(re.match(r"(?i:else)\b", e.strip()) for e in claim.exceptions)
        and not any(d.code == "FORMULA_OR_UNIT_DRIFT" for d in bound)
    ):
        bound.append(
            AuditDefect(code="FORMULA_OR_UNIT_DRIFT", severity="SUBSTANTIVE", quote=anchor.text)
        )
    if (
        branch.inverted
        and obl.polarity in {"REQUIRED", "NEUTRAL"}
        and not any(d.code == "NEGATION_INVERSION" for d in bound)
    ):
        bound.append(
            AuditDefect(code="NEGATION_INVERSION", severity="SUBSTANTIVE", quote=anchor.text)
        )
    return bound


def evaluate_sources(sources, batch, inventories, votes, required_roles, index, unresolved):
    """Return the quorum decision and repair attribution without mutating inputs."""
    conditional_view = cache(_conditional_view)
    claims = batch.grouped()
    physical = {item.candidate_id: item for item in batch.physical_evidence}
    defects = defaultdict(list)
    det_refs = defaultdict(list)
    by_defect_sig = defaultdict(list)
    unmet_by_source = defaultdict(lambda: defaultdict(list))
    for binding in index.bindings:
        if binding.obligation_id:
            sig = (
                binding.source_id,
                binding.code,
                binding.evidence.text if binding.evidence else None,
                binding.detail,
            )
            by_defect_sig[sig].append((binding.role, binding.source_id, binding.obligation_id))
    inv_maps = {
        role: {r.source_id: r for r in inventories.get(role, ())} for role in required_roles
    }
    source_by_id = {source["id"]: source for source in sources}
    shared_claims = defaultdict(set)
    anchors = defaultdict(set)
    # Corroboration requires the same resolved evidence and the same single claim.
    covered = defaultdict(lambda: defaultdict(list))
    for role in required_roles:
        for row in votes.get(role, ()):
            key = row.source_id
            if key not in inv_maps[role]:
                continue
            items = {o.id: o for o in inv_maps[role][key].obligations}
            for d in row.dispositions:
                if d.disposition == "COVERED" and len(d.claim_ids) == 1:
                    anchor = index.obligation_evidence[role, key, d.obligation_id]
                    covered[key, anchor, d.claim_ids[0]][role].append(items[d.obligation_id])
                    anchors[key, d.claim_ids[0]].add(anchor)

    @cache
    def allowed_subjects(key, cid, claim):
        # Use one immutable proof context for both binding and structured grounding.
        evidence = anchors.get((key, cid))
        if not evidence or len(inv_maps) < 2 or claim.statement_type != "formula":
            return frozenset()
        branch = _conditional(unwrap_markdown_sql(source_by_id[key]["text"]))
        if not branch or _single_column_name(branch[1]) is None:
            return frozenset()
        labels = [
            frozenset(
                label
                for obligation in covered[key, anchor, cid].get(role, ())
                for label in _inventory_labels(obligation.applies_to, claim)
            )
            for anchor in evidence
            for role in required_roles
        ]
        common = frozenset.intersection(*labels)
        return common if len(common) == 1 else frozenset()

    for role, rows in votes.items():
        inv_by_source = {r.source_id: r for r in inventories[role]}
        obligations = {
            key: {o.id: o for o in inv.obligations} for key, inv in inv_by_source.items()
        }
        for row in rows:
            key = row.source_id
            views = {
                c.id: SemanticClaimView.from_rule(
                    c.rule, physical.get(c.id), defaulted_fields=c.defaulted_fields
                )
                for c in claims[key]
            }
            peer_only = None
            related = defaultdict(dict)
            disp_by_oid = {}
            for d in row.dispositions:
                disp_by_oid[d.obligation_id] = d.disposition
                if d.disposition == "COVERED":
                    anchor = index.obligation_evidence[role, key, d.obligation_id]
                    related[obligations[key][d.obligation_id].kind == "FORMULA", anchor].update(
                        {cid: views[cid] for cid in d.claim_ids}
                    )
            for obl in inv_by_source[key].obligations if key in inv_by_source else ():
                disp = disp_by_oid.get(obl.id)
                if disp != "COVERED":
                    unmet_by_source[key][disp or "MISSING"].append((role, key, obl.id))
            for disposition in row.dispositions:
                if disposition.disposition == "COVERED":
                    oid = disposition.obligation_id
                    anchor = index.obligation_evidence[role, key, oid]
                    obl = obligations[key][oid]
                    linked = [views[c] for c in disposition.claim_ids]
                    if len(linked) > 1:
                        shared_claims[key].update(disposition.claim_ids)
                    peers = tuple(related[obl.kind == "FORMULA", anchor].values())
                    supporting = (
                        covered[key, anchor, disposition.claim_ids[0]] if len(linked) == 1 else {}
                    )
                    subjects = (
                        allowed_subjects(key, disposition.claim_ids[0], linked[0])
                        if len(linked) == 1
                        else frozenset()
                    )
                    bound = _validate_binding(
                        obl,
                        linked,
                        anchor,
                        peers,
                        conditional_view,
                        source_text=source_by_id[key]["text"],
                        allowed_subjects=subjects,
                        same_claim=supporting.get(role, ()),
                        companion=tuple(
                            o for r, rows_ in supporting.items() if r != role for o in rows_
                        ),
                    )
                    if any(item.code == "TEMPORAL_DRIFT" for item in bound):
                        if peer_only is None:
                            peer_only = _only_peer_intervals(
                                source_by_id[key], claims[key], list(views.values()), inv_maps
                            )
                        if peer_only:
                            bound = [item for item in bound if item.code != "TEMPORAL_DRIFT"]
                    solo_claim = (
                        disposition.claim_ids[0] if len(disposition.claim_ids) == 1 else None
                    )
                    for item in bound:
                        if item.claim_id is None and solo_claim is not None:
                            item = item.model_copy(update={"claim_id": solo_claim})
                        defects[key].append(item)
                        det_refs[key].append((role, key, oid))
                        by_defect_sig[(key, item.code, item.quote, item.detail)].append(
                            (role, key, oid)
                        )
    for source in sources:
        key = source["id"]
        if len(required_roles) < 2:
            for claim in claims[key]:
                label = claim.rule.display_label
                if label and label.strip() != claim.rule.target.strip():
                    defects[key].append(
                        AuditDefect(
                            code="UNSUPPORTED_CLAIM", severity="SUBSTANTIVE", claim_id=claim.id
                        )
                    )
                    det_refs[key].append(None)
        views = [
            SemanticClaimView.from_rule(
                c.rule, physical.get(c.id), defaulted_fields=c.defaulted_fields
            )
            for c in claims[key]
        ]
        adjusted_views = []
        for c, view in zip(claims[key], views, strict=True):
            branch = conditional_view(source["text"], view, allowed_subjects(key, c.id, view))
            adjusted_views.append(branch.view)
            if c.id not in shared_claims[key]:
                continue
            # Generic multi-claim binding cannot prove an individual CASE branch.
            for failed, code in (
                (branch.drift, "FORMULA_OR_UNIT_DRIFT"),
                (branch.inverted, "NEGATION_INVERSION"),
            ):
                if failed and not any(d.claim_id == c.id and d.code == code for d in defects[key]):
                    defects[key].append(
                        AuditDefect(
                            code=code, severity="SUBSTANTIVE", claim_id=c.id, quote=source["text"]
                        )
                    )
                    det_refs[key].append(None)
        # Claim-local annotation comparison only considers assertion and conditions.
        # Keep non-plain scopes (operators, numbers, dates, restriction cues) on the full path.
        plain = all(
            v.unit in ("", "不适用")
            and not v.exceptions
            and not v.filters
            and not any(v.interval)
            and not v.formula
            and (
                not v.scope
                or v.scope in ("全部", "不适用")
                or (
                    re.fullmatch(
                        r"[\u4e00-\u9fffA-Za-z]+(?:[：:\-·/ ](?:[\u4e00-\u9fffA-Za-z]+))*",
                        v.scope.strip(),
                    )
                    and not re.search(
                        r"仅|只|限|除|排|不含|不得|必须|禁止|若|当|大于|小于|超过|以上|以下|至",
                        v.scope,
                    )
                )
            )
            for v in adjusted_views
        )
        structured = structured_defects(
            source["text"],
            "\n".join(view.text for view in adjusted_views),
            intervals=claim_intervals(views),
            allow_subset=True,
            claims=adjusted_views if plain else None,
            raw_source=source["text"],
        )
        if any(d.code == "TEMPORAL_DRIFT" for d in structured) and _only_peer_intervals(
            source, claims[key], views, inv_maps
        ):
            structured = [d for d in structured if d.code != "TEMPORAL_DRIFT"]
        defects[key].extend(structured)
        det_refs[key].extend([None] * len(structured))
    for row in batch.source_coverage:
        if row.pending_reason or row.exclusion_basis or not row.rule_ids:
            defects[row.source_id].append(
                AuditDefect(code="MISSING_OBLIGATION", severity="SUBSTANTIVE")
            )
            det_refs[row.source_id].append(None)
    for row in unresolved:
        defects[row.source_id].append(
            AuditDefect(code="UNRESOLVED_REFERENCE", severity="SUBSTANTIVE")
        )
        det_refs[row.source_id].append(None)
    high_risk = set().union(*(m.keys() for m in inv_maps.values()))
    bindings_by_role_source = defaultdict(list)
    for binding in index.bindings:
        bindings_by_role_source[binding.role, binding.source_id].append(binding)
    by_defect_index = {key: list(det_refs[key]) for key in claims}
    for role in required_roles:
        vote_map = {r.source_id: r for r in votes.get(role, ())}
        for key in claims:
            vote = vote_map.get(key)
            inv = inv_maps[role].get(key)
            if not vote or (key in high_risk and not inv):
                continue
            role_bindings = bindings_by_role_source.get((role, key), ())
            recent = (
                role_bindings[-len(vote.defects) :]
                if vote.defects and len(role_bindings) >= len(vote.defects)
                else ()
            )
            use_recent = len(recent) == len(vote.defects) and all(
                b.code == d.code
                and (b.evidence.text if b.evidence else None) == d.quote
                and b.detail == d.detail
                for b, d in zip(recent, vote.defects, strict=True)
            )
            for idx, d in enumerate(vote.defects):
                if use_recent and recent[idx].obligation_id:
                    by_defect_index[key].append((role, key, recent[idx].obligation_id))
                elif inv and d.quote:
                    span_hits = [o for o in inv.obligations if o.source_span == d.quote]
                    if len(span_hits) > 1 and d.detail and d.code != "CLASSIFICATION_LOSS":
                        narrowed = [
                            o
                            for o in span_hits
                            if o.value_or_operator and o.value_or_operator in d.detail
                        ]
                        if len(narrowed) == 1:
                            span_hits = narrowed
                    by_defect_index[key].append(
                        (role, key, span_hits[0].id) if len(span_hits) == 1 else None
                    )
                else:
                    by_defect_index[key].append(None)
            actual_disp = {d.obligation_id: d.disposition for d in vote.dispositions}
            for obl in inv.obligations if inv else ():
                if actual_disp.get(obl.id) != "COVERED":
                    by_defect_index[key].append((role, key, obl.id))
    decision = evaluate_quorum(
        claims,
        {role: SemanticAuditResponse(verdicts=rows) for role, rows in votes.items()},
        required_verifiers=required_roles,
        inventories_by_verifier=inventories,
        deterministic_defects_by_source=defects,
    )
    return decision, dict(
        by_defect_sig=dict(by_defect_sig),
        unmet_by_source=dict(unmet_by_source),
        by_defect_index=by_defect_index,
    )
