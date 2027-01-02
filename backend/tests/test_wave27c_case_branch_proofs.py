"""Synthetic single-WHEN branch proofs and Stage 2 rejection controls."""

import pytest
import sqlglot
from test_wave19d_stage2_decision import proof
from test_wave24c_case_semantic_proofs import NEGATED, PRED, accepted

from semantica_agent.modules.distillation.semantic_decision import (
    _conditional_view,
    prove_case_fallback,
)
from semantica_agent.semantic_audit.binding import SemanticClaimView

CASE_NOTE = "CASE WHEN 条件不为 TRUE 时，记录对求和贡献为 0。"
IN_NOTE = "当 `col_type` 的 IN 条件未为真时，该行对汇总的贡献值为 0。"
EXCLUDE = f"{PRED} 的记录不计入指标甲"
PAIR = f"{EXCLUDE}；{CASE_NOTE}"
EXTRA = " WHEN col_z = 1 THEN col_b"


def binding(note, *, predicate=NEGATED, extra="", conditions=(), subjects=()):
    source = f"SUM(CASE WHEN {predicate} THEN col_val{extra} ELSE 0 END)"
    claim = SemanticClaimView(
        "formula",
        source,
        formula=source,
        target="指标甲",
        object_name="对象甲",
        conditions=conditions or (predicate,),
        exceptions=(note,) if note else (),
    )
    return _conditional_view(source, claim, frozenset(subjects))


@pytest.mark.parametrize("prefix", ["", "WHEN ", "  wHeN\t"])
def test_exact_then_fragment(prefix):
    condition = f"{prefix}{NEGATED} THEN col_val"
    assert accepted(NEGATED, ["ELSE 0"], conditions=[condition])


@pytest.mark.parametrize(
    "body",
    [
        f"WHEN {NEGATED} THEN col_val",
        f"{PRED} THEN col_val",
        f"{NEGATED} THEN col_b",
        f"{NEGATED} THEN col_val{EXTRA}",
        f"{NEGATED} /* x */ THEN col_val",
        f"{NEGATED} THEN col_val -- x",
        f"{NEGATED} THEN col_val ELSE 1",
    ],
)
def test_reject_changed_then_fragment(body):
    assert not accepted(NEGATED, ["ELSE 0"], conditions=[f"WHEN {body}"])


@pytest.mark.parametrize("note", [CASE_NOTE, IN_NOTE])
def test_independent_sum_opt_in(note):
    assert accepted(PRED, [note])
    assert accepted(PRED, [], conditions=[PRED, note])
    for flag in ("allow_case_wording", "allow_named_column"):
        expected = "complete" if (note == CASE_NOTE) == (flag == "allow_case_wording") else None
        assert proof(note, predicate=PRED, **{flag: True}) == expected
    for kind in (None, "AVG", "COUNT", "MIN", "MAX"):
        assert not accepted(PRED, [note], kind=kind)


@pytest.mark.parametrize("trigger", ["未为真", "未判为真", "未判定为真", "不为真", "为假或未知"])
@pytest.mark.parametrize(
    "pattern",
    [
        "wHeN 条件{}时,该记录对指标甲总和的求和项取 -2.5.",
        "CASE WHEN 条件{}时，ELSE -2.5",
        "col_type 的 in 判断{}时，记录对指标甲求和贡献为 -2.5",
        "当 col_type 的 IN 判定{}时，该行求和项为 -2.5",
    ],
)
def test_numeric_forms(trigger, pattern):
    note = pattern.format(trigger)
    assert accepted(PRED, [note], fallback="-2.5")
    assert not accepted(PRED, [note], fallback="-2.50")


@pytest.mark.parametrize("note", [CASE_NOTE, IN_NOTE])
@pytest.mark.parametrize("suffix", ["", " -- x", " /* x */", ";", " + 1"])
def test_multi_when_and_suffixes(note, suffix):
    text = note + suffix
    assert binding(text, predicate=PRED, extra=EXTRA).drift
    assert binding("", predicate=PRED, extra=EXTRA, conditions=(PRED, text)).drift
    if suffix:
        assert not accepted(PRED, [text])


@pytest.mark.parametrize("note", [CASE_NOTE, IN_NOTE])
def test_quoted_trigger_is_data(note):
    for quote in ("'", '"'):
        literal = f"col_z = {quote}{note}{quote}"
        assert not binding("", predicate=literal, extra=EXTRA).drift


@pytest.mark.parametrize("note", [CASE_NOTE, IN_NOTE])
def test_owner_and_numeric_gates(note):
    owned = note.replace("对", "对指标甲")
    assert accepted(PRED, [owned])
    assert not accepted(PRED, [owned.replace("指标甲", "指标乙")])
    for value in ("NULL", "'0'"):
        assert not accepted(PRED, [note.replace("0", value)], fallback=value)


@pytest.mark.parametrize(
    "predicate",
    [
        NEGATED,
        "col_type IN ()",
        "col_type IN UNNEST([1])",
        "col_z IN ('A')",
        f"{PRED} AND col_z = 1",
        "col_type = 1",
    ],
)
def test_named_trigger_requires_direct_positive_list(predicate):
    assert proof(IN_NOTE, predicate=predicate, allow_named_column=True) is None


@pytest.mark.parametrize("column", ["`col_type", "col_type`"])
def test_unbalanced_identifier(column):
    assert not accepted(PRED, [IN_NOTE.replace("`col_type`", column)])


@pytest.mark.parametrize("label", ["指标甲", "对象甲", "别名甲", "col_val"])
@pytest.mark.parametrize("sep", [";", "；"])
def test_paired_proof_preserves_metadata(label, sep):
    exclusion = EXCLUDE.replace("指标甲", label)
    for note in (exclusion + sep + CASE_NOTE, CASE_NOTE + sep + exclusion):
        result = binding(note, subjects=("别名甲",))
        assert not result.drift and not result.inverted
        assert result.complete_fallback and result.fallback_exception == "0"
        assert result.excluded_membership == (NEGATED, ("'A'", "'B'"))
        assert result.view.exceptions == (NEGATED,)


@pytest.mark.parametrize("predicate", ["col_type IN (SELECT col_z FROM t_x)", "t_x.* IN ('A')"])
def test_named_trigger_rejects_subquery_and_star(predicate):
    test = sqlglot.parse_one(predicate, read="doris")
    assert prove_case_fallback(
        IN_NOTE, predicate, "0", test, agg_kind="SUM", allow_named_column=True
    ) is None


def test_when_without_case_still_requires_opt_in_for_new_trigger():
    note = "WHEN 条件不为true时,ELSE 0."
    assert proof(note, predicate=PRED) is None
    assert proof(note, predicate=PRED, allow_case_wording=True) == "complete"
    assert not accepted(NEGATED, ["ELSE 1"], conditions=[f"WHEN {NEGATED} THEN col_val"])


def test_paired_stage_two_and_quoted_separators():
    assert accepted(NEGATED, [PAIR], conditions=[f"WHEN {NEGATED} THEN col_val"])
    assert accepted(NEGATED, [f"{PRED} 的记录不按 col_val 计入；ELSE 0"])
    predicate = NEGATED.replace("'A'", "'A;；'").replace("'B'", '"B；;"')
    assert not binding(f"{predicate[4:]} 的记录不计入指标甲;ELSE 0", predicate=predicate).drift


@pytest.mark.parametrize(
    "note",
    [
        PAIR.replace("col_type", "col_z"),
        PAIR.replace("'A'", "'C'"),
        PAIR.replace("指标甲", "指标乙"),
        PAIR.replace(PRED, NEGATED),
        EXCLUDE,
        EXCLUDE + ";",
        EXCLUDE + ";FALSE -> 0",
        EXCLUDE + ";ELSE 1",
        PAIR + ";ELSE 0",
        PAIR + " -- x",
        PAIR + " /* x */",
        PAIR + ";SELECT 1",
        PAIR + " + 1",
        EXCLUDE + ";" + EXCLUDE,
        "ELSE 0;ELSE 0",
    ],
)
def test_reject_unproven_pair(note):
    assert not accepted(NEGATED, [note])


def test_pair_requires_single_zero_sum_and_excluded_membership():
    assert not accepted(NEGATED, [PAIR], extra=EXTRA)
    assert not accepted(NEGATED, [PAIR.replace("0", "1")], fallback="1")
    assert not accepted(PRED, [PAIR.replace(PRED, "col_type NOT IN ('A', 'B')")])
    for sep in (";", "；"):
        for text in (
            f"{NEGATED} 的记录不计入 col_val{sep}ELSE 0",
            f"ELSE 0{sep}{NEGATED} 的记录不计入 col_val",
        ):
            assert binding(text, predicate=PRED).drift
    for kind in (None, "COUNT", "AVG"):
        assert not accepted(NEGATED, [f"{PRED} 的记录不计入 col_val;ELSE 0"], kind=kind)


def test_round1_s1_s2_s3_s4_r1_regressions():
    # S1: malformed C2 backtick identifiers cannot bypass multi-WHEN guard.
    for column in ("`col_type", "col_type`"):
        bad = IN_NOTE.replace("`col_type`", column)
        for suffix in ("", " -- foo", " /* a */", ";", " + 1"):
            assert not accepted(PRED, [bad + suffix], extra=EXTRA)
    # S2: paired exclusion requires valid literal IN membership metadata.
    for pred, excl in (
        ("NOT col_type IN ()", "col_type IN () 的记录不计入指标甲;ELSE 0"),
        ("NOT col_type IN UNNEST([1])", "col_type IN UNNEST([1]) 的记录不计入 col_val;ELSE 0"),
        ("NOT col_type IN (col_b)", "col_type IN (col_b) 的记录不计入指标甲;ELSE 0"),
        ("col_z = 1", "NOT col_z = 1 的记录不计入 col_val;ELSE 0"),
    ):
        assert binding(excl, predicate=pred).drift
    # S3: legacy bare CASE wording stays consistent regardless of opt-in.
    legacy = "WHEN 条件不为真时，该行贡献为 0"
    assert accepted(PRED, [legacy], kind=None)
    assert proof(legacy, predicate=PRED, agg_kind=None, allow_case_wording=False) == "complete"
    assert proof(legacy, predicate=PRED, agg_kind=None, allow_case_wording=True) == "complete"
    # S4: token-based optional WHEN stripping supports WHEN(pred).
    paren = binding("", predicate="(col_z = 1)", conditions=("WHEN(col_z = 1) THEN col_val",))
    assert not paren.drift
    # R1: backtick-quoted Doris identifiers containing semicolons stay intact.
    assert accepted("NOT `col;z` IN ('A')", ["`col;z` IN ('A')", "ELSE 0"])
