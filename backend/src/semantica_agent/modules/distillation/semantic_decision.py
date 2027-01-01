"""Pure Stage 2 decisions for live audits and frozen receipt reconstruction."""

import re
from collections import defaultdict
from dataclasses import dataclass, replace
from functools import cache

import sqlglot
from sqlglot import exp
from sqlglot.tokens import TokenType

from semantica_agent.semantic_audit.binding import (
    _NEGATIVE,
    SemanticClaimView,
    _case_repetitions,
    _sql_expression,
    claim_intervals,
    validate_semantic_binding,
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


def _valid_scalar_branch(node) -> bool:
    if node is None:
        return False
    return not any(
        isinstance(item, (exp.Star, exp.Placeholder))
        or (isinstance(item, exp.Tuple) and not item.expressions)
        for item in node.walk()
    )


def _conditional(text):
    """Recognize one complete searched CASE, optionally inside a single-arg aggregate."""
    if not re.search(r"\bcase\s+when\b", text, re.I):
        return None
    tree = _sql_expression(text)
    if isinstance(tree, exp.AggFunc):
        if any(k != "this" and v not in (None, False, []) for k, v in tree.args.items()):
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
    if not (_valid_scalar_branch(then_expr) and _valid_scalar_branch(default)):
        return None
    markers = (TokenType.WHEN, TokenType.THEN, TokenType.ELSE, TokenType.END)
    tokens = [t for t in sqlglot.tokenize(text, read="doris") if t.token_type in markers]
    if tuple(t.token_type for t in tokens) != markers:
        return None
    when, then, alternative, end = tokens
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
    col_name: str = ""
    identifiers: frozenset[str] = frozenset()
    complete_fallback: bool = False


def _conjuncts(node):
    node = node.unnest()
    if isinstance(node, exp.And):
        return [*_conjuncts(node.this), *_conjuncts(node.expression)]
    return [node]


_FALLBACK_PROSE = (
    r"(?:(?P<subject>\w*?)(?:为假|不成立)或(?:为)?未知时"
    r"|不满足上述条件或为未知时|否则)(?:\s*[,，])?\s*"
    r"(?:取值为|取|计为|记为|返回)\s*"
)
_FALLBACK_SUBJECTS = frozenset(
    "条件 该条件 上述条件 此条件 判断条件 筛选条件 某条件 该 上述 此".split()
)
_OUTCOME = (
    r"(?i:FALSE\s*(?:或|OR|/)\s*UNKNOWN|UNKNOWN\s*(?:或|OR|/)\s*FALSE|(?P<single>FALSE|UNKNOWN))"
    r"\s*(?:时[,，]|->|→|=>)\s*"
)


def _fallback_annotation(item, predicate, fallback, test):
    return _fallback_coverage(item, predicate, fallback, test) is not None


def _fallback_coverage(item, predicate, fallback, test):
    value = re.escape(fallback)
    quoted = re.fullmatch(r"'(?:[^'\\]|\\.|'')*'", fallback)
    outside = item.replace(fallback, " ") if fallback else item
    if re.search(r"[^\S \t\r\n]", item) or re.search(r"/\*|\*/|--|;", outside):
        return None
    if quoted or re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?|(?i:NULL)", fallback):
        prose = re.fullmatch(rf"{_FALLBACK_PROSE}{value}\s*。?", item.strip())
        if prose:
            subject = prose["subject"] or ""
            if not subject or subject in _FALLBACK_SUBJECTS:
                return "complete"
            if {c.name for c in test.find_all(exp.Column)} == {subject}:
                return "complete"
            return None
    outcome = rf"(?:(?i:WHEN)\s+{re.escape(predicate)}\s*(?:的结果为|IS)\s*)?"
    outcome += _OUTCOME
    result = rf"(?:(?i:ELSE)\s+|(?:该行)?(?:贡献|取|返回)\s*)?{value}"
    match = re.fullmatch(
        rf"(?:{outcome}{result}|(?i:ELSE)\s+{value}"
        rf"|(?P<label>\w*?)条件不为真时[,，]\s*(?:该行)?取\s*{value}"
        rf"\s*(?:（(?i:ELSE)\s+{value}）|\((?i:ELSE)\s+{value}\)))",
        item.strip(),
    )
    if not match:
        return None
    label = match["label"]
    if label and label not in {"该", "上述", "此"} and (
        _NEGATIVE.search(label)
        or "除" in label
        or {c.name for c in test.find_all(exp.Column)} != {label}
    ):
        return None
    return "partial" if match["single"] else "complete"


def _has_then(text):
    if not re.search(r"\bTHEN\b", text, re.I):
        return False
    try:
        return any(t.token_type == TokenType.THEN for t in sqlglot.tokenize(text, read="doris"))
    except sqlglot.errors.TokenError:
        return False


def _conditions_consistent(conditions, test, predicate, fallback, case) -> bool:
    if not conditions:
        return True
    parsed = []
    for item in conditions:
        if _fallback_annotation(item, predicate, fallback, test):
            continue
        if ";" in item or "--" in item or "/*" in item:
            return False
        if _has_then(item):
            fragment = _sql_expression(f"CASE WHEN {item} ELSE {fallback} END")
            if (
                fragment != case
                or any(n.comments for n in fragment.walk())
                or fragment.sql(dialect="doris") != case.sql(dialect="doris")
            ):
                return False
            parsed.append(test)
            continue
        expr = _sql_expression(item)
        if expr is None or any(node.comments for node in expr.walk()):
            return False
        parsed.append(expr.unnest())
    if not parsed:
        return False
    if all(expr == test and expr.sql() == test.sql() for expr in parsed):
        return True
    expected = _conjuncts(test)
    actual = [part for expr in parsed for part in _conjuncts(expr)]
    return len(expected) > 1 and sorted(map(repr, actual)) == sorted(map(repr, expected))


def _looks_like_fallback(item):
    return re.match(
        rf"(?:{_FALLBACK_PROSE}|\w*条件(?:不为真|为假)时|ELSE\b|"
        rf"(?:WHEN\s+.+?(?:的结果为|IS)\s*)?{_OUTCOME})",
        item.strip(),
        re.I | re.S,
    )


def _conditional_view(text, claim):
    """Keep branch metadata local to the validator. Never modify the frozen claim."""
    unchanged = _BranchBinding(claim)
    if claim.statement_type != "formula":
        return unchanged
    text = unwrap_markdown_sql(text)
    branch = _conditional(text)
    if not branch:
        if re.search(r"\bcase\b[\s\S]*\bwhen\b", text, re.I) and any(
            _looks_like_fallback(e) for e in (*claim.exceptions, *claim.conditions)
        ):
            return _BranchBinding(claim, drift=True)
        return unchanged
    predicate, test, fallback, exclusive_fallback, unique_fallback, case = branch
    exact = (
        unwrap_markdown_sql(claim.assertion) == text and unwrap_markdown_sql(claim.formula) == text
    )
    negated = isinstance(test, (exp.Not, exp.NEQ))
    if not exact:
        return _BranchBinding(claim, drift=True, inverted=not negated)
    reps = _case_repetitions(text, claim)
    if reps and reps == set(claim.exceptions):
        non_rep_conditions = [c for c in claim.conditions if c not in reps]
        if _conditions_consistent(non_rep_conditions, test, predicate, fallback, case):
            return unchanged
        return _BranchBinding(claim, drift=True, inverted=True)
    if not _conditions_consistent(claim.conditions, test, predicate, fallback, case):
        return _BranchBinding(claim, drift=True, inverted=True)
    inverse = None
    if isinstance(test, exp.Not):
        inverse = test.this.unnest()
    elif isinstance(test, exp.NEQ):
        inverse = exp.EQ(this=test.this.copy(), expression=test.expression.copy())
    elif isinstance(test, (exp.In, exp.EQ)):
        inverse = exp.Not(this=test.copy())
    fallbacks = complements = 0
    complete_fallback = False
    for item in claim.exceptions:
        coverage = _fallback_coverage(item, predicate, fallback, test)
        if coverage:
            complete_fallback = coverage == "complete"
            fallbacks += 1
            continue
        # A complementary predicate describes FALSE only. UNKNOWN still takes ELSE.
        expression = item.strip()
        if fallback == "0" and isinstance(case.args["ifs"][0].args["true"], exp.Column):
            operand = case.args["ifs"][0].args["true"].sql(dialect="doris")
            expression = re.sub(rf"\s*时不计入\s*{re.escape(operand)}$", "", expression)
        if ";" in expression or "--" in expression or "/*" in expression:
            return _BranchBinding(claim, drift=True, inverted=True)
        if re.match(r"(?i:else)\b", item.strip()) and not negated:
            # Preserve the historical inversion-only receipt for a positive CASE.
            return _BranchBinding(claim, inverted=True)
        parsed = _sql_expression(expression)
        if (
            inverse is None
            or parsed != inverse
            or parsed.sql() != inverse.sql()
            or any(node.comments for node in parsed.walk())
        ):
            return _BranchBinding(claim, drift=True, inverted=True)
        complements += 1
    if complements > 1:
        return _BranchBinding(claim, drift=True, inverted=True)
    conditions = tuple(
        c for c in claim.conditions if not _fallback_annotation(c, predicate, fallback, test)
    )
    has_then = any(_has_then(c) for c in conditions)
    then_operand = case.args["ifs"][0].args["true"].sql(dialect="doris") if has_then else None
    view = replace(
        claim, conditions=conditions, exceptions=(predicate,) if complements and negated else ()
    )
    excluded_membership = None
    col_name = ""
    identifiers = frozenset()
    if (
        isinstance(inverse, exp.In)
        and isinstance(inverse.this, exp.Column)
        and inverse.expressions
        and all(isinstance(member, exp.Literal) for member in inverse.expressions)
    ):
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
        col_name=col_name,
        identifiers=identifiers,
        complete_fallback=complete_fallback,
        fallback_exception=fallback if fallbacks == 1 and claim.conditions else None,
        unique_fallback=unique_fallback,
        stripped_numeric_fallback=(
            fallback
            if (fallbacks or len(conditions) < len(claim.conditions))
            and re.fullmatch(r"-?\d+(?:\.\d+)?", fallback)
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


def _validate_binding(
    obl, linked, anchor, peers, conditional_view, *, source_text=None, same_claim=(), companion=()
):
    if len(linked) != 1:
        return validate_semantic_binding(obl, linked, anchor, related_claims=peers)
    claim = linked[0]
    full_text = source_text if source_text is not None else anchor.text
    full_span = anchor.text == obl.source_span and full_text == anchor.text
    if claim.statement_type != "formula":
        return validate_semantic_binding(
            obl, linked, anchor, related_claims=peers, same_claim=same_claim, companion=companion
        )
    branch = conditional_view(full_text, claim)
    if not full_span:
        if obl.kind != "EXCEPTION":
            return validate_semantic_binding(obl, linked, anchor, related_claims=peers)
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
            return validate_semantic_binding(obl, [claim], anchor, related_claims=peers)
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
        and not branch.drift
        and not branch.inverted
        and branch.excluded_membership
        and branch.complete_fallback
        and branch.unique_fallback
        and branch.fallback_exception is not None
    ):
        predicate, members = branch.excluded_membership
        target = (obl.value_or_operator or "").strip()
        applies_to = (obl.applies_to or "").strip()
        owned = (
            not applies_to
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
    if branch.drift and not any(d.code == "FORMULA_OR_UNIT_DRIFT" for d in bound):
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
                    peers = tuple(related[obl.kind == "FORMULA", anchor].values())
                    supporting = (
                        covered[key, anchor, disposition.claim_ids[0]] if len(linked) == 1 else {}
                    )
                    bound = _validate_binding(
                        obl,
                        linked,
                        anchor,
                        peers,
                        conditional_view,
                        source_text=source_by_id[key]["text"],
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
        structured = structured_defects(
            source["text"],
            "\n".join(conditional_view(source["text"], v).view.text for v in views),
            intervals=claim_intervals(views),
            allow_subset=True,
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
