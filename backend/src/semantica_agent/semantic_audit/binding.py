"""Deterministic checks on independently inventoried semantic dimensions."""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from .contracts import AuditDefect, ObligationItem
from .grounding import (
    _COMPARISON,
    _extract_calls,
    _facts,
    _strip_assignment,
    parse_formula_ast,
    structured_defects,
)
from .wire import ResolvedEvidence


@dataclass(frozen=True)
class SemanticClaimView:
    statement_type: str
    assertion: str
    conditions: tuple[str, ...] = ()
    exceptions: tuple[str, ...] = ()
    formula: str = ""
    unit: str = ""
    interval: tuple[str | None, str | None] = (None, None)
    filters: tuple[str, ...] = ()
    scope: str = ""

    @classmethod
    def from_rule(cls, rule, physical=None):
        return cls(
            rule.statement_type,
            rule.assertion,
            tuple(getattr(rule, "conditions", ())),
            tuple(getattr(rule, "exceptions", ())),
            getattr(rule, "formula", None) or "",
            getattr(rule, "unit", ""),
            (getattr(rule, "effective_from", None), getattr(rule, "effective_to", None)),
            tuple(f.expression for f in physical.filters if f.kind == "REQUIRED")
            if physical
            else (),
            rule.applicable_scope or "",
        )

    @property
    def text(self):
        return "\n".join(
            v
            for v in (
                self.assertion,
                self.formula,
                self.unit,
                *self.conditions,
                *self.exceptions,
                *self.filters,
                self.scope,
                *self.interval,
            )
            if v
        )


_DATE = re.compile(r"\d{4}-\d\d-\d\d")
_NUMBER = re.compile(r"(?<![a-zA-Z_\d])([+-]?\d+(?:\.\d+)?)\s*(%?)")
_NEGATIVE = re.compile(
    r"不|未|无|非|禁止|除外|排除|剔除|以外|!=|<>|≠|\b(?:no|not|never|exclude\w*|except\w*|unless|without|omit\w*|forbidden|prohibited)\b",
    re.I,
)
_COMPARATORS = (
    (r"≥|不低于|不小于|不少于|至少|大于等于|\b(?:at least|no less than)", ">="),
    (r"≤|不高于|不大于|不超过|至多|小于等于|\b(?:at most|no more than)", "<="),
    (r"大于|高于|超过|\b(?:more|greater) than", ">"),
    (r"小于|低于|\bless than", "<"),
)


def _normalize(text):
    for pattern, op in _COMPARATORS:
        text = re.sub("(?:" + pattern + r")(?=\s*[+-]?\d)", op, text, flags=re.I)
    return text


def _numbers(text):
    return {(Decimal(n), u) for n, u in _NUMBER.findall(_DATE.sub(" ", text))}


_QUALIFIED_OPERAND = re.compile(
    r"(?:仅限|排除|剔除|不含|非|\b(?:only|exclude|except)\s+)([^\W\d_]+)"
    r"|(?<![^\W\d_])([^\W\d_]+?)(?:除外|以外)",
    re.I,
)


def _constraint_operands(text):
    return {(before or after).casefold() for before, after in _QUALIFIED_OPERAND.findall(text)}


def _constraint_text(claims, excluded, evidence):
    values = []
    for claim in claims:
        values.extend(claim.exceptions if excluded else claim.conditions)
        if claim.statement_type in {"exception", "boundary", "filter", "enum"}:
            values.append(claim.assertion)
        values.extend(f for f in claim.filters if f in evidence.text)
    return _normalize("\n".join(values))


_START = re.compile(r"(?:自|从)\s*\d{4}-\d\d-\d\d|起|开始|生效|\b(?:since|from|starting)\b", re.I)
_END = re.compile(r"截至|截止|至.*止|\b(?:until|through|before|effective\s+to)\b", re.I)
_HISTORICAL = re.compile(r"历史|曾经|已下线|\b(?:historical|formerly|previously)\b", re.I)
_CURRENT = re.compile(r"当前|现行|目前|\b(?:current(?:ly)?|now)\b", re.I)


def claim_intervals(claims):
    intervals = {c.interval for c in claims}
    for c in claims:
        if c.statement_type == "boundary":
            dates = _DATE.findall(c.assertion)
            if len(dates) == 2:
                intervals.add(tuple(dates))
    return intervals


def _period_preserved(original, claims, text):
    if (
        _HISTORICAL.search(original)
        and not _CURRENT.search(original)
        and _CURRENT.search(text)
        and not _HISTORICAL.search(text)
    ) or (
        _CURRENT.search(original)
        and not _HISTORICAL.search(original)
        and _HISTORICAL.search(text)
        and not _CURRENT.search(text)
    ):
        return False
    dates = _DATE.findall(original)
    if len(dates) == 2:
        return tuple(dates) in claim_intervals(claims)
    if len(dates) != 1:
        return not dates or set(dates) <= set(_DATE.findall(text))
    date = dates[0]
    for i, marker in enumerate((_START, _END)):
        if marker.search(original):
            return any(
                c.interval[i] == date
                or (
                    c.statement_type == "boundary"
                    and date in c.assertion
                    and marker.search(c.assertion)
                )
                for c in claims
            )
    return any(
        date in c.interval or (c.statement_type == "boundary" and date in c.assertion)
        for c in claims
    )


def _subjects(text, comparison):
    subjects = set()
    for m in _COMPARISON.finditer(text):
        if (m[1], Decimal(m[2]), m[3]) == comparison:
            subject = re.search(r"[\w.]+$", text[: m.start()].rsplit("\n", 1)[-1].rstrip())
            if subject:
                subjects.add(subject[0].casefold())
    return subjects


def _comparisons_preserved(
    original, literal, numbers, text, *, single_claim=True, combined_text=""
):
    expected = _facts(literal)[0]
    orig_facts = _facts(original)[0]
    cand_facts = _facts(text)[0]
    if not expected:
        candidates = {fact for fact in orig_facts if not numbers or fact[1:] in numbers}
        if len(candidates) == 1 or (single_claim and not literal and candidates):
            expected = candidates
    if not expected <= cand_facts:
        return False
    if not literal and orig_facts and combined_text and not orig_facts <= _facts(combined_text)[0]:
        return False
    check_facts = expected or (orig_facts & cand_facts)
    for fact in check_facts:
        before = _subjects(literal, fact) or _subjects(original, fact)
        after = _subjects(text, fact)
        if not before or not after:
            continue
        if not literal and single_claim and len(before) > 1:
            if not all(any(a in b or b in a for a in after) for b in before):
                return False
        elif not any(a in b or b in a for a in before for b in after):
            return False
        if not literal and not single_claim and combined_text and len(before) > 1:
            after_all = _subjects(combined_text, fact)
            if after_all and not all(any(a in b or b in a for a in after_all) for b in before):
                return False
    return True


_CLAUSE_SEP = re.compile(r"[，,；;。.\n]+")


def _positive_clause_inverted(original, literal, statements, linked_claims):
    if not _NEGATIVE.search(original):
        return bool(_NEGATIVE.search(statements)) or all(
            c.statement_type == "exception"
            or (c.exceptions and not _matches_positive_condition(original, c.conditions))
            for c in linked_claims
        )
    src_clauses = [c.strip() for c in _CLAUSE_SEP.split(original) if c.strip()]
    pos_clauses = [c for c in src_clauses if not _NEGATIVE.search(c)]
    neg_clauses = [c for c in src_clauses if _NEGATIVE.search(c)]
    if not pos_clauses:
        return False
    if all(c.statement_type == "exception" for c in linked_claims):
        return True
    positive_facts = [
        (fact, _subjects(clause, fact)) for clause in pos_clauses for fact in _facts(clause)[0]
    ]
    neg_ops = set().union(*(_constraint_operands(c) for c in neg_clauses)) if neg_clauses else set()
    pos_ops = set().union(*(_constraint_operands(c) for c in pos_clauses)) - neg_ops

    def hits_positive(clause_text):
        clause_facts = _facts(clause_text)[0]
        for fact, before in positive_facts:
            if fact in clause_facts:
                after = _subjects(clause_text, fact)
                if not before or not after or any(a in b or b in a for a in before for b in after):
                    return True
        if pos_ops:
            clause_ops = _constraint_operands(clause_text) - neg_ops
            if clause_ops and any(a in b or b in a for a in pos_ops for b in clause_ops):
                return True
        return False

    for clause in (c.strip() for c in _CLAUSE_SEP.split(statements) if c.strip()):
        if _NEGATIVE.search(clause) and hits_positive(clause):
            return True
    if all(
        c.exceptions
        and any(hits_positive(_normalize(exc)) for exc in c.exceptions)
        and not any(_matches_positive_condition(pc, c.conditions) for pc in pos_clauses)
        for c in linked_claims
    ):
        return True
    return False


def _matches_positive_condition(original, conditions):
    for condition in conditions:
        candidate = _normalize(condition)
        if candidate and candidate in original:
            return True
        if _constraint_operands(original) & _constraint_operands(candidate):
            return True
        values = _numbers(original)
        if (
            values
            and values <= _numbers(candidate)
            and _comparisons_preserved(original, "", values, candidate)
        ):
            return True
    return False


def _formula_preserved(original, literal, linked, related):
    tree = parse_formula_ast(original, allow_assignment=True)
    if tree and tree[0] != "value":
        local = [parse_formula_ast(c.formula, allow_assignment=True) for c in linked if c.formula]
        if not local:
            return False
        if any(actual != tree for actual in local):
            component = parse_formula_ast(literal, allow_assignment=True)
            if not component or any(actual not in (tree, component) for actual in local):
                return False
            if not any(
                parse_formula_ast(c.formula, allow_assignment=True) == tree
                for c in related
                if c.formula
            ):
                return False
    else:
        combined = "\n".join(c.formula for c in related if c.formula)
        if _facts(original)[1] and not _facts(original)[1] <= _facts(combined)[1]:
            return False
    formulas = "\n".join(c.formula for c in linked if c.formula)
    if not literal and (not tree or tree[0] == "value") and len(related) > len(linked):
        return bool(formulas)
    expected = literal if _extract_calls(literal) else original
    return _facts(expected)[1] <= _facts(formulas)[1]


def validate_semantic_binding(
    obligation: ObligationItem,
    linked_claims: Sequence[SemanticClaimView],
    evidence: ResolvedEvidence,
    *,
    related_claims: Sequence[SemanticClaimView] = (),
) -> list[AuditDefect]:
    def defect(code):
        return [AuditDefect(code=code, severity="SUBSTANTIVE", quote=obligation.source_span)]

    if evidence.text != obligation.source_span or not linked_claims:
        return defect("MISSING_OBLIGATION")
    kind = obligation.kind
    required = obligation.polarity == "REQUIRED"
    excluded = obligation.polarity == "EXCLUDED" or kind in {"EXCEPTION", "NEGATION"}
    if all(
        c.statement_type in {"skip", "reference", "scenario", "process"} for c in linked_claims
    ) and (excluded or kind in {"FORMULA", "CONDITION", "FILTER", "BOUNDARY", "UNIT", "PERIOD"}):
        return defect("CLASSIFICATION_LOSS")
    if required and all(c.statement_type in {"skip", "reference"} for c in linked_claims):
        return defect("MISSING_OBLIGATION")
    text = _normalize("\n".join(c.text for c in linked_claims))
    original = _normalize(evidence.text)
    literal = _normalize(obligation.value_or_operator or "")
    literal_numbers = _numbers(literal)
    src = (
        literal if literal_numbers or _extract_calls(literal) or _DATE.search(literal) else original
    )
    if required and not excluded:
        statements = _normalize(
            "\n".join(
                v
                for c in linked_claims
                for v in (c.assertion, c.formula, *c.conditions, *c.filters)
            )
        )
        if _positive_clause_inverted(original, literal, statements, linked_claims):
            return defect("NEGATION_INVERSION")
    if (
        kind == "PERIOD" or (_DATE.search(literal) and len(_DATE.findall(original)) == 2)
    ) and not _period_preserved(original, linked_claims, text):
        return defect("TEMPORAL_DRIFT")
    if kind == "UNIT" and literal and not _NUMBER.fullmatch(literal):
        if literal not in {c.unit for c in linked_claims} and not (
            not any(ch.isalnum() for ch in literal) and literal in text
        ):
            return defect("FORMULA_OR_UNIT_DRIFT")
    formula_ast = kind == "FORMULA" and parse_formula_ast(original, allow_assignment=True)
    errors = structured_defects(
        _strip_assignment(src) if formula_ast else src,
        text,
        intervals=claim_intervals(linked_claims),
        allow_subset=not literal,
    )
    if errors:
        return errors
    if kind == "FORMULA":
        if not _formula_preserved(
            original, literal, linked_claims, related_claims or linked_claims
        ):
            return defect("FORMULA_OR_UNIT_DRIFT")
        formulas = "\n".join(c.formula for c in linked_claims if c.formula)
        if formulas:
            text = _normalize(formulas)
    if excluded or (required and kind in {"CONDITION", "FILTER"}):
        text = _constraint_text(linked_claims, excluded, evidence)
        code = "EXCEPTION_OMISSION" if excluded else "CONDITION_OMISSION"
        if not text or (
            excluded and not _NEGATIVE.search(text) and not any(c.exceptions for c in linked_claims)
        ):
            return defect(code)
        expected = _constraint_operands(src)
        actual = _constraint_operands(text)
        if expected and actual and not any(a in b or b in a for a in expected for b in actual):
            return defect(code)
        if (
            literal
            and literal in original
            and not literal_numbers
            and re.fullmatch(r"\w+", literal)
            and literal not in text
        ):
            return defect(code)
    numbers = _numbers(src)
    if literal_numbers:
        original_numbers = _numbers(original)
        numbers = {
            (value, "%")
            if (value, unit) not in original_numbers and (value, "%") in original_numbers
            else (value, unit)
            for value, unit in literal_numbers
        }
    if literal_numbers or (
        len(numbers) == 1
        and kind in {"FORMULA", "CONDITION", "FILTER", "PERIOD", "UNIT", "BOUNDARY", "FACT"}
    ):
        if not numbers <= _numbers(text):
            return defect("FORMULA_OR_UNIT_DRIFT")
    if (
        not formula_ast
        and (
            literal_numbers
            or kind in {"FORMULA", "CONDITION", "FILTER", "PERIOD", "UNIT", "BOUNDARY", "FACT"}
        )
        and _facts(original)[0]
    ):
        single = len(related_claims or linked_claims) <= len(linked_claims)
        combined_text = _normalize("\n".join(c.text for c in (related_claims or linked_claims)))
        if not _comparisons_preserved(
            original,
            literal,
            numbers,
            text,
            single_claim=single,
            combined_text=combined_text,
        ):
            return defect("FORMULA_OR_UNIT_DRIFT")
    return []
