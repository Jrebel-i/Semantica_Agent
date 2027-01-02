"""Synthetic SUM fallback annotations for one searched CASE."""

import pytest
from test_wave19d_stage2_decision import proof
from test_wave19g_native_projection import build as build_native_plan
from test_wave24c_case_semantic_proofs import NEGATED, PRED, accepted

from semantica_agent.modules.distillation.semantic_decision import _conditional_view
from semantica_agent.semantic_audit.binding import SemanticClaimView

BRANCH = "进入 CASE 的 ELSE 分支时，该记录的求和项为 0。"
LIST = "col_type 列表匹配条件不为真时，该行贡献为 0"
OWNED = "当 `COL_TYPE` 列表匹配条件未判定为真时,该记录对 指标甲 求和的贡献值为 0."


@pytest.mark.parametrize("note", [BRANCH, LIST, OWNED])
def test_stage_two_accepts_complete_annotation_in_either_field(note):
    assert accepted(PRED, [note])
    assert accepted(PRED, [], conditions=[PRED, note])


@pytest.mark.parametrize("note", [BRANCH, LIST])
def test_independent_opt_in(note):
    assert proof(note, predicate=PRED) is None
    assert proof(note, predicate=PRED, allow_case_wording=True) == (
        "complete" if note == BRANCH else None
    )
    assert proof(note, predicate=PRED, allow_named_column=True) == (
        "complete" if note == LIST else None
    )


def test_else_branch_accepts_negated_predicate_and_exact_decimal():
    note = "进入cAsE的eLsE分支时,该行贡献值为-2.5."
    assert proof(note, predicate=NEGATED, fallback="-2.5", allow_case_wording=True) == "complete"


@pytest.mark.parametrize("trigger", ["未为真", "未判为真", "未判定为真", "不为真", "为假或未知"])
def test_list_match_requires_positive_membership(trigger):
    note = LIST.replace("不为真", trigger)
    assert proof(note, predicate=PRED, allow_named_column=True) == "complete"
    for predicate in (
        NEGATED,
        "col_type = 'A'",
        f"{PRED} AND col_b = 1",
        "col_type IN ()",
        "col_type IN UNNEST([1, 2])",
    ):
        assert proof(note, predicate=predicate, allow_named_column=True) is None


@pytest.mark.parametrize(
    "context",
    [{"target": "指标甲"}, {"object_name": "指标甲"}, {"allowed_subjects": {"指标甲", "指标丙"}}],
)
def test_named_owner_requires_exact_match(context):
    assert proof(OWNED, predicate=PRED, allow_named_column=True, **context) == "complete"
    for note in (OWNED.replace("指标甲", "指标乙"), OWNED.replace("COL_TYPE", "col_other")):
        assert proof(note, predicate=PRED, allow_named_column=True, **context) is None


def test_list_match_supports_multiword_and_optional_owner_and_rejects_unbalanced_backticks():
    multiword = OWNED.replace("指标甲", "ABC DEF")
    assert proof(multiword, predicate=PRED, allow_named_column=True, target="ABC DEF") == "complete"
    assert proof(multiword, predicate=PRED, allow_named_column=True, target="ABC DEG") is None
    optional_owner = "当 `COL_TYPE` 列表匹配条件未判定为真时,该记录对求和的贡献值为 0."
    assert proof(optional_owner, predicate=PRED, allow_named_column=True) == "complete"
    for malformed in (
        OWNED.replace("`COL_TYPE`", "`COL_TYPE"),
        OWNED.replace("`COL_TYPE`", "COL_TYPE`"),
    ):
        assert proof(malformed, predicate=PRED, allow_named_column=True, target="指标甲") is None


@pytest.mark.parametrize("note", [BRANCH, LIST])
@pytest.mark.parametrize("kind", [None, "AVG", "COUNT", "MIN", "MAX"])
def test_only_sum_accepts_contributions(note, kind):
    assert proof(
        note, predicate=PRED, agg_kind=kind, allow_case_wording=True, allow_named_column=True
    ) is None


@pytest.mark.parametrize("note", [BRANCH, LIST])
@pytest.mark.parametrize("value", ["1", "0.0", "'0'", "NULL", "0 /* a */", "0 -- a", "0;", "0 + 1"])
def test_exact_numeric_fallback_only(note, value):
    changed = note.replace("0", value)
    assert proof(changed, predicate=PRED, allow_case_wording=True, allow_named_column=True) is None
    if value in ("'0'", "NULL"):
        assert proof(
            changed,
            predicate=PRED,
            fallback=value,
            allow_case_wording=True,
            allow_named_column=True,
        ) is None


@pytest.mark.parametrize("note", [BRANCH, LIST, OWNED])
@pytest.mark.parametrize("suffix", ["", " -- foo", " /* a */", ";", " + 1", " 额外说明", "\nfoo"])
@pytest.mark.parametrize("in_conditions", [True, False])
def test_multi_when_reports_drift(note, suffix, in_conditions):
    text = f"{note}{suffix}"
    source = f"SUM(CASE WHEN {PRED} THEN col_val WHEN col_b = 1 THEN col_b ELSE 0 END)"
    claim = SemanticClaimView(
        "formula",
        source,
        formula=source,
        conditions=(PRED, text) if in_conditions else (PRED,),
        exceptions=() if in_conditions else (text,),
    )
    assert _conditional_view(source, claim).drift
    assert not accepted(
        PRED,
        [] if in_conditions else [text],
        conditions=[PRED, text] if in_conditions else None,
        extra=" WHEN col_b = 1 THEN col_b",
    )


@pytest.mark.parametrize(
    "literal_cond",
    [
        "col_label = '进入 CASE 的 ELSE 分支时，该记录的求和项为 0'",
        'col_label = "col_type 列表匹配条件不为真时，该行贡献为 0"',
    ],
)
def test_multi_when_guard_ignores_quoted_doris_literals(literal_cond):
    source = f"SUM(CASE WHEN {PRED} THEN col_val WHEN {literal_cond} THEN col_b ELSE 0 END)"
    claim = SemanticClaimView(
        "formula",
        source,
        formula=source,
        conditions=(PRED, literal_cond),
        exceptions=(),
    )
    assert not _conditional_view(source, claim).drift


@pytest.mark.parametrize("note", [BRANCH, BRANCH.replace("的求和项", "贡献值"), LIST])
def test_native_projection_requires_opt_in(note):
    predicate = PRED.replace("col_type", "col_z")
    plan = build_native_plan(
        sql=f"SUM(CASE WHEN {predicate} THEN col_b ELSE 0 END)",
        conditions=(predicate,),
        exceptions=(note.replace("col_type", "col_z"),),
        grain=False,
    )
    assert not plan.docs
    assert {b["code"] if isinstance(b, dict) else b.code for b in plan.review_blockers} == {
        "PUBLIC_TEXT_UNSAFE"
    }
