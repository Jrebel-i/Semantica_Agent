from decimal import Decimal

import pytest

from semantica_agent.semantic_audit.binding import SemanticClaimView, validate_semantic_binding
from semantica_agent.semantic_audit.contracts import ObligationItem
from semantica_agent.semantic_audit.grounding import (
    _extract_calls,
    _facts,
    extract_calendar_dates,
    extract_numeric_facts,
    validate_public_content,
)
from semantica_agent.semantic_audit.public_text import (
    contains_sql_arithmetic,
    contains_sql_predicate_or_expression,
    unsafe_public_text,
)
from semantica_agent.semantic_audit.wire import INVENTORY_LITERAL_GUIDANCE, ResolvedEvidence


@pytest.mark.parametrize(
    "text",
    [
        "Use x + y here.",
        "Use x - 5 here.",
        "Use a/b here.",
        "Use a * b here.",
        "Use a & b here.",
        "Use a | b here.",
        "flags | 1 | 2",
        "x + A/B",
        "10 * A/B",
        "| key | x - .5 dollars per order |",
        "key | expr\n--- | ---\na | x - .5 dollars per order",
        "x-y_2",
        "col_1-col_2",
        "db.left-db.right",
        "10-x",
        "x + -y",
        "x - -y",
        "x - +5",
        "x - .5",
        "Use a - ((b)) here.",
        "~x",
        "- -x",
        "Use (x + y) / z here.",
    ],
)
def test_arithmetic_is_detected_in_prose(text):
    assert contains_sql_predicate_or_expression(text)
    assert validate_public_content([text]) == []
    assert validate_public_content(["zone-a/internal.md"]) == ["PHYSICAL_LEAK"]
    assert validate_public_content(["sk-secret1234567890"]) == ["SENSITIVE_CONTENT"]


@pytest.mark.parametrize(
    "text",
    [
        "The business-screening filter is not fixed.",
        "non-fixed business-rule check",
        "2026-07-01",
        "2026/07/01",
        "2026-7-1",
        "Y/N",
        " Y/N ",
        "Choose Y/N.",
        "支持 Y/N 选项",
        "A/B",
        "AIR-ORDER-001",
        "UTF-8",
        "ISO-8601",
        "Use UTF-8 encoding.",
        "采用 UTF-8 与 ISO-8601 格式。",
        "2026 (otherwise 0)",
    ],
)
def test_safe_public_text_stays_safe(text):
    assert not contains_sql_predicate_or_expression(text)
    assert not validate_public_content([text])


@pytest.mark.parametrize(
    "text,expected",
    [
        ("UTF-8", False),
        ("ISO-8601", False),
        ("Use UTF-8 encoding.", False),
        ("采用 UTF-8 与 ISO-8601 格式。", False),
        ("Choose Y/N.", False),
        ("a <=> b", False),
        ("a | b", False),
        ("a & b", True),
        ("a ^ b", True),
        ("x + y", True),
        ("x - 5", True),
        ("a * b", True),
    ],
)
def test_contains_sql_arithmetic_consistency(text, expected):
    assert contains_sql_arithmetic(text) is expected


def test_filter_clause_classifier_accepts_hyphen_code_prose():
    from semantica_agent.modules.distillation import semantic_extract as se

    assert se._extract_filter_clause_field.__wrapped__("Use UTF-8 encoding.") is None
    assert se._extract_filter_clause_field.__wrapped__("采用 UTF-8 与 ISO-8601 格式。") is None


def test_default_scope_label_remains_safe():
    assert not unsafe_public_text("default scope >= 80% fixed")


@pytest.mark.parametrize(
    "table",
    [
        "| status | amount |\n|---|---|\n| open | 10 |",
        "status | amount\n--- | ---\nopen | 10",
        "status | amount\n-- | --\nopen | 10",
        "| status | amount |",
    ],
)
def test_markdown_table_pipe_is_not_arithmetic(table):
    assert not contains_sql_predicate_or_expression(table)
    assert not validate_public_content([table])


def test_numeric_facts_ignore_codes_and_keep_clean_literals():
    assert extract_numeric_facts(
        "'7C' '8B' HKG-TRAVELTOKA2-LCC %-DC2-% AIR-ORDER-001 ISO-8601 UTF-8 "
        "v2.1 12.3C 1.5e5 1e-5 2026-07-01 2026/07/01 2026-7-1 "
        "'500' '0.05' 100万 -3.5 50% -.5% 3.5%YoY 10."
    ) == {
        (Decimal("500"), ""),
        (Decimal("0.05"), ""),
        (Decimal("100"), ""),
        (Decimal("-3.5"), ""),
        (Decimal("50"), "%"),
        (Decimal("-0.5"), "%"),
        (Decimal("3.5"), "%"),
        (Decimal("10"), ""),
    }
    assert extract_calendar_dates("2026-07-01 2026/07/02 2026-7-3") == {
        (2026, 7, 1),
        (2026, 7, 2),
        (2026, 7, 3),
    }
    assert _facts("flag = 7C")[0] == set()
    assert _facts("date = 2026/07/01")[0] == set()


@pytest.mark.parametrize("kind", ["FACT", "CONDITION", "FILTER", "BOUNDARY", "SCOPE"])
@pytest.mark.parametrize(
    "original,literal,candidate,expect_defect",
    [
        ("code 7C", "7C", "code 8B", True),
        ("code '7C'", "'7C'", "code '8B'", True),
        ("code 7C and threshold 8", "7C", "code 7C", False),
        ("code 7C and threshold >= 8", "7C", "code 7C", False),
        ("code '7C' and threshold 8", "'7C'", "code 7C", False),
        ("value 3.5%YoY", "3.5%YoY", "value 3.5", True),
        ("value -.5%", "-.5%", "value 5%", True),
        ("version v2.1", "v2.1", "version 1", True),
        ("version v2.1", "v2.1", "version v2.1.1", True),
        ("version v2.1", "v2.1", "version v2.1.", False),
        ("code = 7C", "7C", "code = 7C", False),
        ("date 2026/07/01", "2026/07/01", "date 2026/07/02", True),
        ("date 2026-7-1", "2026-7-1", "date 2026-7-2", True),
        ("date 2026/07/01", "2026/07/01", "date 2026-07-01", False),
    ],
)
def test_semantic_binding_preserves_code_numeric_and_date_literals(
    kind, original, literal, candidate, expect_defect
):
    obligation = ObligationItem(
        id="o",
        kind=kind,
        polarity="REQUIRED",
        source_span=original,
        value_or_operator=literal,
    )
    evidence = ResolvedEvidence("s", "p", 1, 1, None, None, original)
    linked = SemanticClaimView("boundary", candidate)
    defects = validate_semantic_binding(obligation, [linked], evidence)
    assert bool(defects) is expect_defect


@pytest.mark.parametrize(
    "original,candidate",
    [
        ("date 2026/07/01", "date 2026/07/02"),
        ("date 2026-7-1", "date 2026-7-2"),
    ],
)
def test_period_binding_detects_non_iso_date_drift(original, candidate):
    obligation = ObligationItem(
        id="o",
        kind="PERIOD",
        polarity="REQUIRED",
        source_span=original,
        value_or_operator=original.split()[-1],
    )
    evidence = ResolvedEvidence("s", "p", 1, 1, None, None, original)
    linked = SemanticClaimView("boundary", candidate)
    assert [d.code for d in validate_semantic_binding(obligation, [linked], evidence)] == [
        "TEMPORAL_DRIFT"
    ]


def test_call_tokens_reject_digit_leading_names_and_keep_calls():
    assert _extract_calls("8B (otherwise 0), 2026 (x), db.fn(x), 中文函数（x）, x NOT IN (1)") == {
        (False, "db.fn", ("x",)),
        (False, "中文函数", ("x",)),
        (True, "in", ("1",)),
    }


def test_inventory_literal_guidance_covers_exact_value_rules():
    for phrase in (
        "[alias, line, start_offset, end_offset, exact_text]",
        "Prefer value_ref",
        "same source wholly inside the cited evidence",
        "Use either value_ref or value_or_operator, never both",
        (
            "Never concatenate aliases or rewrite operators, whitespace, "
            "punctuation, numbers, units, dates, or signs"
        ),
        "exact contiguous substring of the cited evidence",
        "omit both optional value fields",
        "preserve the complete obligation through kind, polarity, evidence, and applicability",
    ):
        assert phrase in INVENTORY_LITERAL_GUIDANCE


def test_r3_edge_cases_arithmetic_linear_pipes_dates_and_codes():
    import time

    from semantica_agent.semantic_audit.grounding import structured_defects
    from semantica_agent.semantic_audit.public_text import (
        _mask_markdown_table_pipes,
        contains_sql_arithmetic,
    )

    assert contains_sql_arithmetic("flags | 10 * A/B") is True

    start = time.monotonic()
    _mask_markdown_table_pipes(" " * 8000 + "a | b")
    assert time.monotonic() - start < 0.2

    def check(kind, original, literal, candidate):
        obligation = ObligationItem(
            id="o",
            kind=kind,
            polarity="REQUIRED",
            source_span=original,
            value_or_operator=literal,
        )
        evidence = ResolvedEvidence("s", "p", 1, 1, None, None, original)
        linked = SemanticClaimView("boundary", candidate)
        return [d.code for d in validate_semantic_binding(obligation, [linked], evidence)]

    assert check(
        "PERIOD", "2026/07/01 to 2026/07/02", "2026/07/01", "2026/07/02 to 2026/07/01"
    ) == ["TEMPORAL_DRIFT"]
    assert check("PERIOD", "2026/07/01 to 2026/07/02", "2026/07/01", "2026/07/01") == [
        "TEMPORAL_DRIFT"
    ]
    assert check("FILTER", "date >= 2026/07/01", None, "date <= 2026/07/01") == [
        "FORMULA_OR_UNIT_DRIFT"
    ]
    assert check("FILTER", "date >= 2026/07/01", None, "date >= 2026-07-01") == []
    assert [
        d.code
        for d in structured_defects(
            "2026-01-01 to 2026-12-31, date 2026/07/01",
            "2026-01-01 to 2026-12-31, date 2026/07/02",
        )
    ] == ["FORMULA_OR_UNIT_DRIFT"]
    assert check("SCOPE", "code AIR-ORDER-001", "AIR-ORDER-001", "code AIR-ORDER-001-2") == [
        "FORMULA_OR_UNIT_DRIFT"
    ]
    assert check("FACT", "code 7C and threshold >= 8", "7C", "code 7C and discount >= 8") == [
        "FORMULA_OR_UNIT_DRIFT"
    ]
    assert check("FACT", "code 7C and threshold >= 8", "7C", "code 7C and threshold <= 8") == [
        "FORMULA_OR_UNIT_DRIFT"
    ]
    assert check("FACT", "code 7C and threshold >= 8", "7C", "code 7C and threshold >= 9") == [
        "FORMULA_OR_UNIT_DRIFT"
    ]
    assert check("FACT", "code 7C and threshold >= 8", "7C", "code 7C") == []
    assert check(
        "FACT",
        "date 2026-07-01 and threshold >= 8",
        "2026-07-01",
        "date 2026-07-01 and threshold <= 8",
    ) == ["FORMULA_OR_UNIT_DRIFT"]
    assert check(
        "FACT",
        "date 2026-07-01 and threshold >= 8",
        "2026-07-01",
        "date 2026-07-01 and threshold >= 9",
    ) == ["FORMULA_OR_UNIT_DRIFT"]
    assert (
        check(
            "FACT",
            "date 2026-07-01 and threshold >= 8",
            "2026-07-01",
            "date 2026-07-01 and threshold >= 8",
        )
        == []
    )
