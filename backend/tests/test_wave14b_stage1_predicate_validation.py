import pytest
from test_stage1_wave_b import span
from test_wave10a_stage1_evidence import DRIFT, claim, defects
from test_wave_c_stage1 import _disposition, _obligation, _quorum_decision

from semantica_agent.modules.documents.semantic_extraction import trace_defects
from semantica_agent.semantic_audit.contracts import SourceAuditVerdict, SourceObligationInventory
from semantica_agent.semantic_audit.wire import ResolvedEvidence

PREDICATES = [("dim_col IN ('V1', 'V2')", "IN"), ("dim_col = 'V1'", "=")]


def quorum(source, candidate, operator):
    sid, result = _quorum_decision(source, candidate, literal=operator, kind="FILTER")
    codes = {d.code for d in result.defects_by_source[sid]}
    assert (sid in result.accepted_source_ids) == (not codes)
    return codes


@pytest.mark.parametrize("predicate,operator", PREDICATES)
@pytest.mark.parametrize("note", ["说明(≥90%限定)", "说明（≥90%限定）"])
@pytest.mark.parametrize(
    "rendered",
    ["说明(≥90%限定)", "说明（≥90%限定）", "说明，≥90%限定", "说明，>= 90%限定", "说明：>=90%限定"],
)
def test_numeric_annotation(predicate, operator, note, rendered):
    assert not quorum(f"| {predicate} | {note} |", f"{predicate}；{rendered}。", operator)


@pytest.mark.parametrize("predicate,operator", PREDICATES)
@pytest.mark.parametrize(
    "changed",
    [
        "说明，≥80%限定", "说明，≤90%限定", "说明，>90%限定", "说明，≥90限定", "说明，≥90%其他",
        "非说明，≥90%限定", "说明，≥90%限定 OR x", "说明，≥９０%限定", "说明(≥90%限定）",
    ],
)
def test_numeric_mutation(predicate, operator, changed):
    assert DRIFT in quorum(f"| {predicate} | 说明(≥90%限定) |", f"{predicate}，{changed}", operator)


HEADER = "| field | predicate | count | pct |\n|---|---|---|---|"
ROWS = ["| dim_col | dim_col = 'V1' | 4 | 100.0% |", "| dim_col | dim_col = 'V2' | 1 | 20.0% |"]
FLAT = ["dim_col，dim_col = 'V1'；4，100.0%", "dim_col，dim_col = 'V2'；1，20.0%"]
LABELED = "field: dim_col, predicate: dim_col = 'V1', count: 4, pct: 100.0%"


@pytest.mark.parametrize("index", [0, 1])
def test_complete_row(index):
    for candidate in (ROWS[index], FLAT[index], FLAT[index].replace("，", " ").replace("；", " ")):
        assert not quorum(ROWS[index], candidate, "=")


def test_header_must_belong_to_the_table():
    assert not defects(HEADER + "\n" + ROWS[0], claim(LABELED), literal="=")
    assert not defects(HEADER + "\n" + ROWS[0], claim(LABELED.replace(":", "")), literal="=")
    for prefix in ("", HEADER + "\n\n", HEADER.replace("count", "n") + "\n"):
        assert DRIFT in defects(prefix + ROWS[0], claim(LABELED), literal="=")
    for changed in (LABELED.replace("4", "5"), LABELED.replace("pct", "count"), LABELED + " OR x"):
        assert DRIFT in defects(HEADER + "\n" + ROWS[0], claim(changed), literal="=")


@pytest.mark.parametrize(
    "changed",
    [
        "dim_col = 'V1'；4", FLAT[0].split("，", 1)[1], FLAT[0].replace("；4", ""),
        FLAT[0].replace("，100.0%", ""),
        FLAT[0].replace("4", "5"),
        FLAT[0].replace("100.0", "99.0"),
        FLAT[0][:-1], FLAT[0].replace("V1", "V2"), FLAT[0].replace("V1", "Ｖ1"),
        FLAT[0].replace("=", "!="), FLAT[0].replace("4，100.0%", "100.0%，4"), FLAT[0] + " OR 1=1",
    ],
)
def test_row_mutation(changed):
    assert DRIFT in quorum(ROWS[0], changed, "=")


def test_rows_cannot_borrow_claims_or_counts():
    source = "\n".join(ROWS)
    anchor = span("s", source, start_line=11)
    first, second = map(claim, FLAT)
    first.start_line = first.end_line = 11
    second.start_line = second.end_line = 12
    assert not defects(source, first, second, anchor=anchor, literal="=")
    first.summary_claim, second.summary_claim = FLAT[1], FLAT[0]
    assert DRIFT in defects(source, first, second, anchor=anchor, literal="=")
    first.summary_claim = FLAT[0].replace("；4", "；1")
    second.summary_claim = FLAT[1]
    assert DRIFT in defects(source, first, second, anchor=anchor, literal="=")


@pytest.mark.parametrize("extra", ["dim_col = 'V2'", "5", "99.0%", "OR 1=1"])
def test_complete_row_cannot_mask_extra_field(extra):
    assert DRIFT in defects(ROWS[0], claim(ROWS[0], extra), literal="=")


@pytest.mark.parametrize("replacement", ["<", ">="])
def test_comparator_only(replacement):
    source = "| x <= F('V1') | 说明(示例值) |"
    candidate = f"x {replacement} F('V1')；说明，示例值"
    assert quorum(source, candidate, "<=") == {"CONDITION_OMISSION", "MISSING_OBLIGATION"}
    for changed in (
        candidate.replace("V1", "V2"), candidate.replace("示例值", "其他"), candidate + " OR x"
    ):
        assert DRIFT in quorum(source, changed, "<=")


def test_row_obligations_use_the_enclosing_table_and_keep_diagnostics_local():
    source = span("s", HEADER + "\n" + "\n".join(ROWS))
    inventory = SourceObligationInventory(
        source_id="s",
        obligations=[_obligation(str(i), row, "=", "FILTER") for i, row in enumerate(ROWS)],
    )
    vote = SourceAuditVerdict(
        source_id="s",
        verdict="PASS",
        dispositions=[_disposition("0", ("a",)), _disposition("1", ("b",))],
    )
    anchors = {
        str(i): ResolvedEvidence("s", "section", i + 3, i + 3, None, None, row)
        for i, row in enumerate(ROWS)
    }
    first = claim(LABELED)
    second = claim("field: dim_col, predicate: dim_col = 'V2', count: 1, pct: 20.0%")
    first.start_line = first.end_line = 3
    second.start_line = second.end_line = 4

    def findings():
        return {
            (d._binding, d.code)
            for d in trace_defects(
                inventory, vote, {"a": first, "b": second}, evidence_by_id=anchors,
                role="verifier_1", span=source,
            )
        }

    assert not findings()
    first.summary_claim = LABELED.replace("4", "5")
    second.summary_claim = second.summary_claim.replace("=", "!=")
    assert (("verifier_1", "s", "0", ("a",)), DRIFT) in findings()


def test_numeric_annotation_requires_one_consistent_claim():
    row = "| x = 'V1' | 说明(≥90%限定) |"
    assert DRIFT in defects(row, claim("x = 'V1'"), claim("说明，≥90%限定"), literal="=")
    for extra in ("OR x", "说明，≥80%限定", "非说明，≥90%限定"):
        assert DRIFT in defects(row, claim("x = 'V1'；说明，≥90%限定", extra), literal="=")


@pytest.mark.parametrize("operator,rendered", [("≤", "<="), (">", ">"), ("<", "<"), ("=", "=")])
def test_other_numeric_comparators(operator, rendered):
    source = f"| x = 'V1' | 说明({operator}7.25%限定) |"
    assert not quorum(source, f"x = 'V1'；说明：{rendered} 7.25%限定", "=")


def test_comparator_and_threshold_change_keep_drift():
    source = "| x <= F('V1') | 说明(≥90%限定) |"
    assert DRIFT in quorum(source, "x < F('V1')；说明，≥80%限定", "<=")


def test_independent_drift_with_shared_source():
    source = span("s", "| x IN ('V1') | 说明(≥90%限定) |\n| y = 'V2' | 说明(≥90%限定) |")
    rows = source.text.splitlines()
    inventory = SourceObligationInventory(
        source_id="s",
        obligations=[
            _obligation("a", rows[0], "IN", "FILTER"),
            _obligation("b", rows[1], "=", "FILTER"),
        ],
    )
    vote = SourceAuditVerdict(
        source_id="s", verdict="PASS", dispositions=[_disposition(k, (k,)) for k in ("a", "b")]
    )
    claims = {"a": claim("x NOT IN ('V1')；说明，≥90%限定"), "b": claim("y = 'v2'；说明，≥90%限定")}
    claims["b"].start_line = claims["b"].end_line = 2
    anchors = {k: span("s", rows[i], start_line=i + 1) for i, k in enumerate(claims)}
    findings = trace_defects(
        inventory, vote, claims, evidence_by_id=anchors, role="verifier_1", span=source
    )
    assert {(d._binding[2], d.code) for d in findings} == {
        ("a", "NEGATION_INVERSION"), ("b", DRIFT)
    }


def test_inversion_only():
    source = "| x IN ('V1') | 说明(≥90%限定) |"
    candidate = "x NOT IN ('V1')；说明，>= 90%限定"
    assert quorum(source, candidate, "IN") == {"NEGATION_INVERSION"}
    for changed in (
        candidate.replace("90", "80"), candidate.replace("V1", "V2"), candidate + " OR x"
    ):
        assert DRIFT in quorum(source, changed, "IN")


def test_b2_partial_offsets_and_disjoint_excerpts_rejected():
    prefix = "| dim_col | dim_col = 'V1' | 4 | 100.0% |"
    full_line = prefix.ljust(120) + " other |"
    full_span = span("s", full_line, start_line=1)
    inv = SourceObligationInventory(
        source_id="s", obligations=[_obligation("o1", prefix, "=", "FILTER")]
    )
    vote = SourceAuditVerdict(
        source_id="s", verdict="PASS", dispositions=[_disposition("o1", ("a",))]
    )
    ev = ResolvedEvidence("s", "sec", 1, 1, 0, len(prefix), prefix)
    disjoint = claim(FLAT[0])
    disjoint.start_line = disjoint.end_line = 1
    disjoint.start_offset, disjoint.end_offset = len(prefix), len(full_line)
    assert DRIFT in {
        d.code
        for d in trace_defects(
            inv, vote, {"a": disjoint}, evidence_by_id={"o1": ev}, role="verifier_1", span=full_span
        )
    }
    # Even matching partial offsets must reject when the physical line has more cells.
    partial_same = claim(FLAT[0])
    partial_same.start_line = partial_same.end_line = 1
    partial_same.start_offset, partial_same.end_offset = 0, len(prefix)
    assert DRIFT in {
        d.code
        for d in trace_defects(
            inv,
            vote,
            {"a": partial_same},
            evidence_by_id={"o1": ev},
            role="verifier_1",
            span=full_span,
        )
    }


def test_b3_exception_polarity_and_unowned_boolean_claim_rejected():
    row_num = "| x = 'V1' | 说明(≥90%限定) |"
    exc_num = claim("x = 'V1'；说明，≥90%限定")
    exc_num.statement_type = "exception"
    assert DRIFT in defects(row_num, exc_num, literal="=")
    exc_multi = claim(FLAT[0])
    exc_multi.statement_type = "exception"
    assert DRIFT in defects(ROWS[0], exc_multi, literal="=")

    # Faithful numeric claim linked alongside another-line claim carrying fabricated Boolean branch.
    two_lines = span("s", row_num + "\n其他说明", start_line=1)
    c1 = claim("x = 'V1'；说明，≥90%限定")
    c1.start_line = c1.end_line = 1
    c2 = claim("OR y")
    c2.start_line = c2.end_line = 2
    ev = ResolvedEvidence("s", "sec", 1, 1, None, None, row_num)
    inv = SourceObligationInventory(
        source_id="s", obligations=[_obligation("o1", row_num, "=", "FILTER")]
    )
    vote = SourceAuditVerdict(
        source_id="s", verdict="PASS", dispositions=[_disposition("o1", ("a", "b"))]
    )
    assert DRIFT in {
        d.code
        for d in trace_defects(
            inv,
            vote,
            {"a": c1, "b": c2},
            evidence_by_id={"o1": ev},
            role="verifier_1",
            span=two_lines,
        )
    }


@pytest.mark.parametrize(
    "intervening",
    [
        "> a | b | c | d\na|b|c|d\n-|-|-|-",
        "# field | predicate | count | pct",
        "```\n| a | b | c | d |\n```",
    ],
)
def test_b4_table_header_cannot_cross_block_boundaries(intervening):
    src = f"{HEADER}\n{intervening}\n{ROWS[0]}"
    assert DRIFT in defects(src, claim(LABELED), literal="=")


def test_b4_fenced_table_does_not_supply_header():
    src = f"```\n{HEADER}\n{ROWS[0]}\n```"
    assert DRIFT in defects(src, claim(LABELED), literal="=")


def test_b5_empty_cells_preserve_width_and_reject_omission():
    assert DRIFT in quorum("| abc | x = 'V1' | | |", "x = 'V1'", "=")
    assert not quorum("| abc | x = 'V1' | | 3 |", "| abc | x = 'V1' | | 3 |", "=")


def test_b6_malformed_second_predicate_rejected():
    bad = "| prefix | x = 'V1' | x = 'wrong |"
    assert DRIFT in quorum(bad, "prefix，x = 'V1'，x = 'wrong", "=")
    assert DRIFT in quorum(bad, bad, "=")


def test_b7_fullwidth_identifier_label_rejected():
    assert DRIFT in quorum("| x = 'V1' | ＳＵＭ(≥90%限定) |", "x = 'V1'；ＳＵＭ，≥90%限定", "=")


def test_b8_repeated_literal_still_rejects_extra_conditions():
    src = r"| `a|b` | x = 'a\|b' | 说明(示例值) |"
    assert not defects(src, claim(r"x = 'a\|b'；说明，示例值"), literal="=")
    for extra in ("OR y", "99%"):
        assert DRIFT in defects(src, claim(r"x = 'a\|b'；说明，示例值", extra), literal="=")


def test_n2_faithful_typed_field_numeric_claim_accepted():
    row = "| x = 'V1' | 说明(≥90%限定) |"
    assert not defects(row, claim("x", "x = 'V1'", "说明(≥90%限定)"), literal="=")


def test_n3_decide_forwards_enclosing_span_across_two_tables():
    from test_wave_c_stage1 import (
        EvidenceIndex,
        Piece,
        Stage1ExtractWireV3,
        _decide,
        group_spans,
        materialize_extract_v3,
    )

    text = "\n".join(
        [
            "| other_f | other_p | other_c | other_pct |",
            "|---|---|---|---|",
            "| k | k = 'Z' | 9 | 50.0% |",
            "",
            "| field | predicate | count | pct |",
            "|---|---|---|---|",
            ROWS[0],
        ]
    )
    lines = [dict(line_no=i + 1, section_id="s", text=t) for i, t in enumerate(text.splitlines())]
    spans = group_spans(Piece(lines, []), 1)
    sp = spans[0]
    index = EvidenceIndex(spans)
    good = materialize_extract_v3(
        Stage1ExtractWireV3(
            sources=[
                dict(
                    source_id=sp.source_id,
                    claims=[dict(term="M", claim=LABELED, type="definition", lines=[7, 7])],
                )
            ]
        ),
        version_id="v",
        spans=spans,
        evidence=index,
    )
    mid = good.mentions[0].mention_id
    ev = ResolvedEvidence(sp.source_id, "s", 7, 7, None, None, ROWS[0])
    invs, votes = {}, {}
    for role in ("verifier_1", "verifier_2"):
        index.obligation_evidence[role, sp.source_id, "o1"] = ev
        invs[role] = {
            sp.source_id: SourceObligationInventory(
                source_id=sp.source_id, obligations=[_obligation("o1", ev, "=", "FILTER")]
            )
        }
        votes[role] = {
            sp.source_id: SourceAuditVerdict(
                source_id=sp.source_id,
                verdict="PASS",
                dispositions=[_disposition("o1", (mid,))],
            )
        }
    res_good = _decide(spans, good, invs, votes, evidence=index)
    assert sp.source_id in res_good.accepted_source_ids

    # Wrong table header labels from table 1 must be rejected for row 7 in table 2.
    wrong_labeled = "other_f: dim_col, other_p: dim_col = 'V1', other_c: 4, other_pct: 100.0%"
    bad = materialize_extract_v3(
        Stage1ExtractWireV3(
            sources=[
                dict(
                    source_id=sp.source_id,
                    claims=[dict(term="M", claim=wrong_labeled, type="definition", lines=[7, 7])],
                )
            ]
        ),
        version_id="v",
        spans=spans,
        evidence=index,
    )
    bad_mid = bad.mentions[0].mention_id
    for role in ("verifier_1", "verifier_2"):
        votes[role][sp.source_id] = SourceAuditVerdict(
            source_id=sp.source_id,
            verdict="PASS",
            dispositions=[_disposition("o1", (bad_mid,))],
        )
    res_bad = _decide(spans, bad, invs, votes, evidence=index)
    assert DRIFT in {d.code for d in res_bad.defects_by_source[sp.source_id]}


def test_r2_subdivided_span_unowned_exception_and_cross_span_fence_rejected():
    from dataclasses import replace

    from test_wave_c_stage1 import (
        EvidenceIndex,
        Piece,
        Stage1ExtractWireV3,
        _decide,
        group_spans,
        materialize_extract_v3,
    )

    # 1. Subdivided partial-line span (span itself has start_offset/end_offset) rejects omission.
    prefix = "| dim_col | dim_col = 'V1' | 4 | 100.0% |"
    frag = replace(span("s", prefix, start_line=1), start_offset=0, end_offset=len(prefix))
    inv = SourceObligationInventory(
        source_id="s", obligations=[_obligation("o1", prefix, "=", "FILTER")]
    )
    vote = SourceAuditVerdict(
        source_id="s", verdict="PASS", dispositions=[_disposition("o1", ("a",))]
    )
    ev = ResolvedEvidence("s", "sec", 1, 1, 0, len(prefix), prefix)
    c_frag = claim(FLAT[0])
    c_frag.start_line = c_frag.end_line = 1
    c_frag.start_offset, c_frag.end_offset = 0, len(prefix)
    assert DRIFT in {
        d.code
        for d in trace_defects(
            inv, vote, {"a": c_frag}, evidence_by_id={"o1": ev}, role="verifier_1", span=frag
        )
    }

    # 2. Unowned linked claim carrying exceptions=["OR y"] rejected on numeric & repeated rows.
    for row_src, good_txt in (
        ("| x = 'V1' | 说明(≥90%限定) |", "x = 'V1'；说明，≥90%限定"),
        (r"| `a|b` | x = 'a\|b' | 说明(示例值) |", r"x = 'a\|b'；说明，示例值"),
    ):
        two = span("s", row_src + "\n其他", start_line=1)
        c1 = claim(good_txt)
        c1.start_line = c1.end_line = 1
        c2 = claim("其他")
        c2.start_line = c2.end_line = 2
        c2.exceptions = ["OR y"]
        ev_r = ResolvedEvidence("s", "sec", 1, 1, None, None, row_src)
        inv_r = SourceObligationInventory(
            source_id="s", obligations=[_obligation("o1", row_src, "=", "FILTER")]
        )
        vote_r = SourceAuditVerdict(
            source_id="s", verdict="PASS", dispositions=[_disposition("o1", ("a", "b"))]
        )
        assert DRIFT in {
            d.code
            for d in trace_defects(
                inv_r,
                vote_r,
                {"a": c1, "b": c2},
                evidence_by_id={"o1": ev_r},
                role="verifier_1",
                span=two,
            )
        }

    # 3. Cross-span fenced table (opening fence in preceding span) does not supply header labels.
    sp1_lines = [dict(line_no=1, section_id="s1", text="```markdown")]
    sp2_lines = [
        dict(line_no=2, section_id="s2", text="| field | predicate | count | pct |"),
        dict(line_no=3, section_id="s2", text="|---|---|---|---|"),
        dict(line_no=4, section_id="s2", text=ROWS[0]),
        dict(line_no=5, section_id="s2", text="```"),
    ]
    spans = group_spans(Piece(sp1_lines + sp2_lines, []), 1)
    assert len(spans) == 2
    sp2 = spans[1]
    index = EvidenceIndex(spans)
    res_ext = materialize_extract_v3(
        Stage1ExtractWireV3(
            sources=[
                dict(source_id=spans[0].source_id, claims=[], skip_reason="fence"),
                dict(
                    source_id=sp2.source_id,
                    claims=[dict(term="M", claim=LABELED, type="definition", lines=[4, 4])],
                ),
            ]
        ),
        version_id="v",
        spans=spans,
        evidence=index,
    )
    mid = res_ext.mentions[0].mention_id
    ev2 = ResolvedEvidence(sp2.source_id, "s2", 4, 4, None, None, ROWS[0])
    invs, votes = {}, {}
    for role in ("verifier_1", "verifier_2"):
        index.obligation_evidence[role, sp2.source_id, "o1"] = ev2
        invs[role] = {
            spans[0].source_id: SourceObligationInventory(
                source_id=spans[0].source_id, obligations=[]
            ),
            sp2.source_id: SourceObligationInventory(
                source_id=sp2.source_id, obligations=[_obligation("o1", ev2, "=", "FILTER")]
            ),
        }
        votes[role] = {
            spans[0].source_id: SourceAuditVerdict(
                source_id=spans[0].source_id, verdict="PASS", dispositions=[]
            ),
            sp2.source_id: SourceAuditVerdict(
                source_id=sp2.source_id,
                verdict="PASS",
                dispositions=[_disposition("o1", (mid,))],
            ),
        }
    decided = _decide(spans, res_ext, invs, votes, evidence=index)
    assert DRIFT in {d.code for d in decided.defects_by_source[sp2.source_id]}
