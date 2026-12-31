from time import process_time

import pytest

from semantica_agent.modules.documents.semantic_extraction import Stage1Mention, trace_defects
from semantica_agent.semantic_audit.binding import SemanticClaimView, validate_semantic_binding
from semantica_agent.semantic_audit.contracts import (
    ObligationDisposition,
    ObligationItem,
    SourceAuditVerdict,
    SourceObligationInventory,
)
from semantica_agent.semantic_audit.grounding import (
    extract_calendar_date_list,
    extract_calendar_dates,
    extract_numeric_facts,
    structured_defects,
)
from semantica_agent.semantic_audit.markdown_projection import project_markdown
from semantica_agent.semantic_audit.wire import ResolvedEvidence


def _check(stage, source, claim, kind="FORMULA", literal=None, *, offset=0):
    obligation = ObligationItem(
        id="o", kind=kind, polarity="REQUIRED", source_span=source, value_or_operator=literal
    )
    evidence = ResolvedEvidence("s", "p", 1, 1, offset, offset + len(source), source)
    formula = kind == "FORMULA"
    if stage == 2:
        view = SemanticClaimView(
            "formula" if formula else "definition", claim, formula=claim if formula else ""
        )
        return validate_semantic_binding(obligation, [view], evidence)
    inventory = SourceObligationInventory(source_id="s", obligations=[obligation])
    vote = SourceAuditVerdict(
        source_id="s",
        verdict="PASS",
        dispositions=[
            ObligationDisposition(obligation_id="o", disposition="COVERED", claim_ids=["c"])
        ],
    )
    mention = Stage1Mention(
        mention_id="c",
        section_id="p",
        start_line=1,
        end_line=1,
        normalized_term="x",
        summary_claim=claim,
        statement_type="formula" if formula else "definition",
        mention_role="formula" if formula else "primary_def",
        triage_category="DEFINITIONAL",
    )
    return list(trace_defects(inventory, vote, {"c": mention}, evidence_by_id={"o": evidence}))


@pytest.mark.parametrize("stage", [1, 2])
@pytest.mark.parametrize(
    "source,claim,kind",
    [
        ("> 1. Start", "Start", "FACT"),
        ("> * A + B", "A + B", "FORMULA"),
        ("1. Start", "Start", "FACT"),
        ("1. A + B", "A + B", "FORMULA"),
        ("**A + B**", "A + B", "FORMULA"),
        ("* A + B", "A + B", "FORMULA"),
        ("- A + B", "A + B", "FORMULA"),
        ("+ A / B", "A / B", "FORMULA"),
        ("[label](https://example.com/v2/report-3.md)", "label", "FORMULA"),
        ("[label](doc_2025.md)", "label", "FACT"),
    ],
)
def test_formatting_adds_no_obligation(stage, source, claim, kind):
    assert not _check(stage, source, claim, kind)


@pytest.mark.parametrize("stage", [1, 2])
@pytest.mark.parametrize(
    "source,claim",
    [
        ("(A+B)*C*(D+E)", "C(D+E)"),
        ("(A)*B*(C)", "B(C)"),
        ("A *B* C", "A+B+C"),
        ("A\n- B", "A B"),
        ("## A + B ##", "A - B"),
        ("A * B", "A + B"),
        ("* Price * Qty", "Price + Qty"),
        ("__A - B__", "B - A"),
        ("**A / B**", "B / A"),
        ("1. A + B", "A * B"),
        ("[A * B](doc_2025.md)", "A + B"),
    ],
)
def test_real_formula_drift_keeps_raw_quote(stage, source, claim):
    defects = _check(stage, source, claim)
    assert ("FORMULA_OR_UNIT_DRIFT", source) in {(d.code, d.quote) for d in defects}


@pytest.mark.parametrize(
    "source,claim",
    [
        ("1. Threshold >= 10", "Threshold"),
        ("## 3. Section", "Section"),
        ("2) **10%**", "10"),
        ("[10](doc_2025.md)", "label"),
        ("* 2025-02-01", "2025-02-02"),
        ("`1. Start`", "Start"),
        ("Price 10", "10. Price"),
        ("Price 10", "[Price](doc/10)"),
    ],
)
def test_missing_literals_still_fail_stage_one(source, claim):
    defects = _check(1, source, claim, "FACT")
    assert ("MISSING_OBLIGATION", source) in {(d.code, d.quote) for d in defects}


def test_project_before_checking_literal_and_condition():
    assert not _check(1, "**A + B**", "A + B", literal="**A + B**")
    assert not _check(1, "1. Start", "Start", "CONDITION")
    assert _check(2, "1. Threshold >= 10", "Threshold", "FACT")


@pytest.mark.parametrize(
    "prefix", ["- ", "+ ", "* ", "1. ", "12) ", "# ", "###### ", "  > 2) ", "> > * "]
)
@pytest.mark.parametrize("mark", ["*", "**", "_", "__", "~~"])
def test_same_character_coordinates(prefix, mark):
    body = "甲😀 + B >= 1.5%"
    raw = f"x:\r\n{prefix}{mark}{body}{mark}\r\nEND"
    view = project_markdown(raw)
    assert view == "x:\r\n" + " " * (len(prefix) + len(mark)) + body + " " * len(mark) + "\r\nEND"
    assert view.index(body) == raw.index(body)


@pytest.mark.parametrize(
    "raw",
    [
        "A * B * C",
        "A*B*C",
        "foo_bar_baz",
        "a + b - c / d = e < f > g % h",
        "x >= 1. Next",
        "1.5",
        "-10 + 3",
        "+7",
        "v2.1 2025-01-01",
        "1234567890. X",
        "#no",
        "####### Title",
        "**broken*",
        "a * spaced *",
        "** no **",
        r"\*a\*",
        "[x](a + 3)",
        "[x](broken/42",
        r"\[x](doc/42)",
        "`**A * B** [x](doc/3)`",
        "`` ` * [x](doc/3) ` ``",
        "`first\n2) **B**`",
        "```sql\r\n* A + B\r\n1. Start\r\n[3](url)\r\n```",
        "~~~\n**A**\n~~~",
        "````\n```\n1. a\n````",
        "```sql\n1. **A**",
    ],
)
def test_non_formatting_and_code_are_verbatim(raw):
    assert project_markdown(raw) == raw


def test_only_link_label_facts_are_obligations():
    raw = '[**x >= 10**](https://example.com/a(2)/2025-01-01?y=42 "v3") + 5'
    view = project_markdown(raw)
    assert len(view) == len(raw)
    assert view.split() == ["x", ">=", "10", "+", "5"]
    assert extract_numeric_facts(raw) == {(10, ""), (5, "")}
    assert not extract_calendar_date_list(raw)
    assert not extract_calendar_dates(raw)
    assert not structured_defects(raw, "x >= 10 + 5")
    assert structured_defects(raw, "x >= 42 + 5")


def test_multiline_link_title_preserves_line_coordinates():
    raw = '[x](doc/3 "a\r\nb") + 4'
    view = project_markdown(raw)
    assert view.split() == ["x", "+", "4"]
    assert view.index("\r\n") == raw.index("\r\n")
    assert view.index("+") == raw.index("+")


def test_code_facts_survive_between_formatted_lines():
    raw = "1. Start\n```sql\n2. **3**\n```\n4. `5`"
    assert extract_numeric_facts(raw) == {(2, ""), (3, ""), (5, "")}


@pytest.mark.parametrize(
    "raw",
    [
        "(A+B)*C*(D+E)",
        "(A)*B*(C)",
        "A *B* C",
        "A *B*(C)",
        "(A)*B* C",
        "A\n- B",
        "A\n+ B",
        "A\n* B",
        "price\r\n- tax",
        "A *B* -C",
    ],
)
def test_arithmetic_is_verbatim(raw):
    assert project_markdown(raw) == raw


@pytest.mark.parametrize("close,opening", list(zip(")]}）］】", "([{（［【", strict=True)))
@pytest.mark.parametrize("mark", ["*", "_"])
def test_group_boundaries(close, opening, mark):
    for raw in (f"A{close}{mark}B{mark}", f"{mark}B{mark}{opening}C"):
        assert project_markdown(raw) == raw


@pytest.mark.parametrize(
    "previous", ["- A", "# A", "", "Items:", "列表：", "End.", "完。", "A;", "完；"]
)
def test_list_context(previous):
    assert project_markdown(previous + "\n- B").endswith("\n  B")


@pytest.mark.parametrize("fragment", ["1. Next", "10. Next", "* B", "# heading"])
def test_fragment_start(fragment):
    assert project_markdown(fragment + "\n1. Next", line_start=False) == fragment + "\n   Next"


@pytest.mark.parametrize("stage", [1, 2])
@pytest.mark.parametrize("source,claim", [("1. Next", "Next"), ("10. Next", "Next"), ("* B", "B")])
def test_offset_evidence(stage, source, claim):
    defects = _check(stage, source, claim, offset=256)
    assert defects and all(d.quote == source for d in defects)
    assert not _check(stage, source, source, offset=256)


def test_structured_drift_keeps_raw_stage_two_quote():
    source = "Threshold >= **10**"
    defects = _check(2, source, "Threshold < 10", "FACT")
    assert [(d.code, d.quote) for d in defects] == [("FORMULA_OR_UNIT_DRIFT", source)]


def test_midline_literal():
    assert _check(1, "x >= 1. Next", "Next", "FACT", "1. Next")


@pytest.mark.parametrize(
    "raw",
    [
        "- ```sql\n  1. **A**\n  ```",
        "```\n> ```\n1. **A**\n```",
        "```markdown\n    ```\n1. **A**\n```",
        "> ~~~~\n~~~\n> ~~~\n> ```\n> ~~~~ tail\n1. **A**\n> ~~~~~  ",
        "> - ```sql\n>   1. **A**\n>   ```",
    ],
)
def test_fence_containers(raw):
    assert project_markdown(raw + "\n1. **B**") == raw + "\n     B  "
    for stage in (1, 2):
        assert _check(stage, raw, "A", "FACT")


@pytest.mark.parametrize("stage", [1, 2])
@pytest.mark.parametrize(
    "source,claim", [("Threshold >= **10**", "Threshold >= 10"), ("[label](<doc/42>)", "label")]
)
def test_visible_comparisons(stage, source, claim):
    assert not structured_defects(source, claim)
    assert not _check(stage, source, claim, "FACT")


def test_visible_obligations():
    assert _check(1, "exclude refunds", "[refunds](not)", "NEGATION")
    assert _check(1, "1. Threshold >= **10**", "Threshold 10", "FACT", "**10**")
    assert not _check(1, "1. Threshold >= **10**", "Threshold >= 10", "FACT", "**10**")


@pytest.mark.parametrize("stage", [1, 2])
def test_heading_number_is_content(stage):
    assert project_markdown("## 3. Section") == "   3. Section"
    assert _check(stage, "## 3. Section", "Section", "FACT")
    assert not _check(stage, "## 3. Section", "Section 3", "FACT")


def test_atx_closer():
    assert project_markdown("## A + B ##  ") == "   A + B     "
    assert project_markdown("## A##") == "   A##"
    assert project_markdown("## A ## B") == "   A ## B"


@pytest.mark.parametrize("sep", [*"\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029", "\r\n"])
def test_link_line_breaks(sep):
    raw = f'[x](doc "a{sep}b")'
    assert project_markdown(raw) == " x        " + sep + "   "


def test_malformed_link_scan():
    raw = "[x](" * 1024
    start = process_time()
    assert project_markdown(raw) == raw
    assert process_time() - start < 0.1
