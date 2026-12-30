"""Composition against the original line coordinates of frozen Evidence."""

import pytest
from test_sql_variant_integration import claim

from semantica_agent.modules.distillation.evidence_identity import (
    Narrative,
    evidence_fingerprint,
    semantic_fingerprint,
)
from semantica_agent.modules.distillation.evidence_ledger import Evidence
from semantica_agent.modules.distillation.metric_admission import (
    AdmissionOutcome,
    evaluate_metric_admission,
)
from semantica_agent.modules.distillation.native_plan import NativePlan
from semantica_agent.modules.distillation.sql_variant_admission import (
    PinnedZoneBCatalog,
    prove_sql_variant,
)
from semantica_agent.modules.distillation.sql_variant_plan import (
    document_variants,
    extract_sql_variant_evidence,
)
from semantica_agent.modules.distillation.topic_evidence import SourceSpan

FORMULA = "SUM(o_price_gap_cny * c2u_bank_rate)"
TABLE = "dm.dm_air_order_item_metrics_d"
EXAMPLE = "| finished_time = '<time>' | 时间筛选(值仅示例) |"
REQUIRED = "| order_status = 'PAID' | 必须执行 |"
DIMENSION = "| finished_time | ✅ | GROUP BY |"
GRAIN = "物理粒度为 item_num"
SOURCE = f"来源表 {TABLE}"
TEXT = f"""{FORMULA}
## 涉及表
- `{TABLE}`
## WHERE 过滤条件
| 条件 | 说明 |
| --- | --- |
{EXAMPLE}
{REQUIRED}
## 维度可拆解性
{DIMENSION}
## 物理粒度
item_num
## 涉及字段
| 字段 | 业务名称 |
| --- | --- |
| finished_time | 完成时间 |
| order_status | 状态 |
"""
CATALOG = PinnedZoneBCatalog.from_tables(
    [dict(table_fqn="hive." + TABLE, grain_candidates=["item_num"],
          columns=["item_num", "o_price_gap_cny", "c2u_bank_rate", "finished_time", "order_status"],
    )],
    b_snapshot_ref="snapshot",
)


def verified(kind, text, line=1, *, raw=None, items=None, target="美元价差", **changes):
    peer = claim(kind, text, line=line, target=target)
    peer.statement = peer.statement.model_copy(update=changes)
    excerpt = text if raw is None else raw
    anchor = dict(peer.sources[0].anchor, parser_version="v1", section_id="s",
                  end_line=line + len(excerpt.splitlines()) - 1)
    link = dict(fingerprint=semantic_fingerprint(peer.statement), physical_evidence=items or [])
    peer.sources = [Evidence(
        anchor=anchor, fingerprint=evidence_fingerprint(anchor, excerpt), mentions=[], rules=[link],
    )]
    return peer


def sections(grain=True):
    claims = [
        verified("formula", FORMULA),
        verified("definition", TABLE, 3, raw=f"- `{TABLE}`", target="来源"),
        verified("filter", EXAMPLE, 7), verified("filter", REQUIRED, 8),
        verified("definition", DIMENSION, 10),
    ]
    if grain:
        claims.append(verified("definition", "item_num", 12, grain="item_num"))
    return claims


def build(claims, text):
    plan = NativePlan({}, claims, True, zone_b_catalog=CATALOG, document_texts={("a", "v1"): text})
    plan.build()
    return plan


def receipt(**values):
    return dict(candidate_id="f", formula=FORMULA, formula_span=FORMULA) | values


@pytest.mark.parametrize("grain", [False, True])
def test_verified_sections_prove_only_declared_grain(grain):
    claims = sections(grain)
    (variant,), ambiguous = document_variants(claims, TEXT, {}, {})
    assert variant.evidence.source_tables == [TABLE]
    assert not ambiguous and not variant.filter_mismatch
    assert variant.evidence.dimension_columns == ["finished_time"]
    assert variant.evidence.grain_columns == (["item_num"] if grain else [])
    assert variant.evidence.required_filters == ["order_status = 'PAID'"]
    assert [(f.kind, f.spans) for f in variant.filter_facts] == [
        ("example", tuple(claims[2].spans())), ("required", tuple(claims[3].spans()))
    ]
    extracted = extract_sql_variant_evidence(claims[0], claims[1:], TEXT)
    assert extracted == (variant.evidence, claims[1:])
    decision = evaluate_metric_admission(prove_sql_variant(variant.evidence, CATALOG))
    assert decision.outcome == (AdmissionOutcome.EXECUTABLE if grain else AdmissionOutcome.PENDING)
    if not grain:
        assert "GRAIN_UNPROVEN" in decision.reason_codes
    plan = build(claims, TEXT)
    assert plan.assets[claims[0].ref].kind == ("metric" if grain else "pending_metric")
    assert all(peer.ref == claims[0].ref for peer in claims)


@pytest.mark.parametrize("damage", ["text", "anchor", "hash", "fallback", "formula", "no_receipt"])
def test_invalid_formula_cannot_recruit_siblings(damage):
    claims = sections()
    item = receipt(formula="AVG(x)") if damage == "formula" else receipt()
    claims[0] = verified("formula", FORMULA, items=[] if damage == "no_receipt" else [item])
    source = claims[0].sources[0]
    source.text = FORMULA
    text = TEXT
    if damage == "anchor":
        source.anchor.update(start_line=2, end_line=2)
    if damage in ("hash", "fallback"):
        source.fingerprint = "0" * 64
    if damage in ("text", "no_receipt"):
        text = TEXT.replace(FORMULA, "AVG(x)")
        if damage == "no_receipt":
            source.fingerprint = evidence_fingerprint(source.anchor, "AVG(x)")
            del source.text
    if damage == "fallback":
        text = ""
    assert not document_variants(claims, text, {}, {})[0]
    assert not build(claims, text).docs


def required_at(pin):
    return dict(kind="REQUIRED", expression="order_status = 'PAID'", source_span=pin)


@pytest.mark.parametrize("values", [
    dict(source_tables=[TABLE]), dict(grain_columns=["item_num"]),
    dict(dimensions=["finished_time"]), dict(filters=[required_at("L8")]),
])
def test_receipt_cannot_borrow_another_sources_excerpt(values):
    parent = verified("formula", FORMULA, items=[receipt(**values)])
    assert not document_variants([parent], TEXT, {}, {})[0]


@pytest.mark.parametrize("decl", [
    "字段 item_num", "物理粒度为 item_num + order_status", "grain item_num/",
    "主键 item_num x", "PRIMARY KEY item_num +", "粒度为 item_num,",
    "物理粒度为 item_num，或 order_status", "物理粒度为 item_num，待确认",
    "物理粒度为 item_num，及子订单号",
])
def test_grain_needs_complete_positive_clause(decl):
    peer = verified("definition", GRAIN, 2, raw=decl, grain="item_num")
    claims = [verified("formula", FORMULA), peer]
    (variant,), _ = document_variants(claims, f"{FORMULA}\n{decl}", {}, {})
    assert not variant.evidence.grain_columns
    if not decl.startswith("字段"):
        assert variant.explicit_grain_invalid


def test_inline_grain_clause_before_chinese_prose_clause_is_grounded():
    line = f"按明细汇总来源表 {TABLE}，粒度 item_num，美元价差={FORMULA}"
    item = receipt(source_tables=[TABLE], grain_columns=["item_num"])
    parent = verified("formula", FORMULA, 1, raw=line, items=[item])
    (variant,), _ = document_variants([parent], line, {}, {})
    assert variant.evidence.source_tables == [TABLE]
    assert variant.evidence.grain_columns == ["item_num"]
    assert not variant.explicit_grain_invalid


@pytest.mark.parametrize("text", [
    "不包含表 ods.other_tbl", "不同于表 ods.other_tbl", "字段 t.name",
    "t.order_status", f"禁用表 {TABLE}", "禁止 GROUP BY finished_time",
    "never use table ods.other_tbl", "instead of GROUP BY finished_time",
])
def test_negative_mentions_and_columns_do_not_declare_sources(text):
    claims = [verified("formula", FORMULA), verified("definition", text, 2)]
    (variant,), _ = document_variants(claims, f"{FORMULA}\n{text}", {}, {})
    assert not variant.peers and not variant.evidence.source_tables
    assert not variant.evidence.dimension_columns


@pytest.mark.parametrize("blocked", [True, False])
def test_only_linked_unblocked_mention_and_grounded_formula_grain_contribute(blocked):
    text = f"{SOURCE}\n{GRAIN}\n{FORMULA}"
    parent = verified("formula", FORMULA, raw=text, grain="item_num")
    peer = verified("definition", SOURCE)
    source = peer.sources[0]
    source.rules[0]["mention_ids"] = ["a"]
    source.mentions = [
        dict(mention_id="a", physical_candidates=[
            dict(proposed_table_ref=TABLE, physical_mapping_blocked=blocked)
        ]),
        dict(mention_id="b", physical_candidates=[dict(proposed_table_ref="other.source")]),
    ]
    (variant,), _ = document_variants([parent, peer], text, {}, {})
    assert variant.evidence.source_tables == ([] if blocked else [TABLE])
    assert variant.evidence.grain_columns == ["item_num"]


@pytest.mark.parametrize("kind", ["filter", "exception", "boundary"])
def test_exclusion_never_inverts_positive_equality(kind):
    assertion = "排除 order_status = 'CANCELLED'"
    claims = sections() + [verified(kind, assertion, 18)]
    text = TEXT + assertion
    (variant,), _ = document_variants(claims, text, {}, {})
    assert variant.evidence.required_filters == ["order_status = 'PAID'"]
    assert claims[-1] in variant.peers
    plan = build(claims, text)
    assert not claims[0].ref or plan.assets[claims[0].ref].kind == "pending_metric"


@pytest.mark.parametrize("kind", ["boundary", "exception", "filter"])
def test_plain_sql_predicate_needs_an_exact_verified_source(kind):
    predicate = "order_status != 'PAID'" if kind == "exception" else "order_status = 'PAID'"
    text = f"{FORMULA}\n## WHERE 过滤条件\n{predicate}"
    parent = verified("formula", FORMULA)
    peer = verified(kind, predicate, 3)
    (variant,), _ = document_variants([parent, peer], text, {}, {})
    assert not variant.filter_mismatch and variant.evidence.required_filters == [predicate]
    assert variant.filter_facts[0].spans == tuple(peer.spans())
    peer.sources[0].text = f"NOT ({predicate})"
    (variant,), _ = document_variants([parent, peer], text, {}, {})
    assert variant.filter_mismatch and not variant.evidence.required_filters


@pytest.mark.parametrize("assertion", ["order_status = 'X'", "order_status = '!='"])
def test_exception_equality_is_not_a_required_predicate(assertion):
    claims = sections() + [verified("exception", assertion, 18)]
    (candidate,), _ = document_variants(claims, TEXT + assertion, {}, {})
    assert candidate.evidence.required_filters == ["order_status = 'PAID'"]
    assert candidate.unresolved_exclusions == [assertion]


@pytest.mark.parametrize("predicate", ["flag = 0", "flag NOT IN (1, 2)", "NOT (flag = 1)"])
def test_explicit_exclusion_sql_preserves_its_sign(predicate):
    claims = [verified("formula", FORMULA), verified("exception", predicate, 2)]
    (candidate,), _ = document_variants(claims, f"{FORMULA}\n{predicate}", {}, {})
    assert candidate.evidence.required_filters == [predicate]
    assert not candidate.unresolved_exclusions


def test_mismatched_assertions_do_not_supply_verified_roles():
    claims = [verified("formula", FORMULA),
              verified("definition", "来源表 ods.wrong", 2, raw=SOURCE),
              verified("definition", "GROUP BY other", 3, raw=DIMENSION),
              verified("filter", "order_status = 'X'", 5, raw=REQUIRED)]
    text = f"{FORMULA}\n{SOURCE}\n{DIMENSION}\n## WHERE\n{REQUIRED}"
    (candidate,), _ = document_variants(claims, text, {}, {})
    assert not candidate.peers and candidate.filter_mismatch


@pytest.mark.parametrize("prefix", [
    "WHERE ", "## WHERE\n", "## WHERE 条件\n", "## 过滤条件\n", "WHERE 条件\n", "过滤条件\n",
])
def test_uncovered_where_blocks_independent_of_heading(prefix):
    claims = sections()
    text = TEXT + prefix + "order_status = 'PAID'"
    assert not build(claims, text).docs
    assert claims[0].blocker_code == "FILTER_EVIDENCE_MISMATCH"


@pytest.mark.parametrize("pin", [None, "L8", "L8-L8"])
def test_unverified_predicate_including_duplicate_needs_its_own_span(pin):
    claims = sections()
    text = TEXT.replace(REQUIRED, REQUIRED + "\n" + REQUIRED)
    if pin:
        claims.pop(3)
        item = receipt(filters=[required_at(pin)])
        claims[0] = verified("formula", FORMULA, raw="\n".join(text.splitlines()[:9]), items=[item])
    lines = {i: SourceSpan(doc_id="a", version_id="v1", start_line=i, end_line=i) for i in (8, 9)}
    (variant,), _ = document_variants(claims, text, lines, {})
    assert variant.filter_mismatch
    assert [s.start_line for f in variant.filter_facts if f.executable for s in f.spans] == [8]
    (variant,), _ = document_variants(claims, text, lines, {}, dropped_lines={9})
    assert not variant.filter_mismatch
    assert not build(claims, text).docs
    assert claims[0].blocker_code == "FILTER_EVIDENCE_MISMATCH"


@pytest.mark.parametrize("field", ["target", "object"])
def test_failed_target_never_lends_physical_values(field):
    parent = verified("formula", FORMULA)
    peer = verified("definition", SOURCE, 2, **{field: "Dropped"})
    (variant,), ambiguous = document_variants([parent, peer], f"{FORMULA}\n{SOURCE}", {}, {},
                                              frozen_formula_targets={"dropped"})
    assert not ambiguous and not variant.peers and not variant.evidence.source_tables


def test_dropped_target_prevents_generic_adoption_but_published_object_is_not_an_owner():
    parent = verified("formula", FORMULA)
    peer = verified("definition", SOURCE, 2, target="来源")
    text = f"{FORMULA}\n{SOURCE}"
    (variant,), ambiguous = document_variants(
        [parent, peer], text, {}, {}, frozen_formula_targets={"lost"}
    )
    assert variant.ambiguous and ambiguous == [peer] and not variant.peers
    peer = verified("definition", SOURCE, 2, object="unrelated")
    (variant,), _ = document_variants([parent, peer], text, {}, {}, all_targets={"unrelated"})
    assert variant.peers == [peer]


@pytest.mark.parametrize("changes", [dict(business_domain="其他"), dict(applicable_scope="其他"),
                                     dict(effective_to="2024-01-01")])
def test_incompatible_sibling_does_not_contribute(changes):
    parent = verified("formula", FORMULA, effective_from="2024-01-02")
    peer = verified("definition", SOURCE, 2, **changes)
    (variant,), _ = document_variants([parent, peer], f"{FORMULA}\n{SOURCE}", {}, {})
    assert not variant.peers and not variant.evidence.source_tables


@pytest.mark.parametrize("end,valid", [("2020-12-31", False), ("2024-01-01", True)])
def test_common_inclusive_interval(end, valid):
    claims = [verified("formula", FORMULA), verified("definition", SOURCE, 2, effective_to=end),
              verified("definition", GRAIN, 3, effective_from="2024-01-01")]
    (variant,), _ = document_variants(claims, f"{FORMULA}\n{SOURCE}\n{GRAIN}", {}, {})
    assert bool(variant.evidence.source_tables and variant.evidence.grain_columns) == valid


@pytest.mark.parametrize("key", ["project_id", "doc_id", "version_id"])
def test_frozen_document_identity_is_required(key):
    parent, peer = sections()[:2]
    peer.sources[0].anchor[key] = "other"
    peer.sources[0].fingerprint = evidence_fingerprint(peer.sources[0].anchor, f"- `{TABLE}`")
    (variant,), _ = document_variants([parent, peer], TEXT, {}, {})
    assert not variant.peers and not variant.evidence.source_tables


def test_generic_siblings_are_ambiguous_across_variants():
    formulas = [verified("formula", FORMULA), verified("formula", "AVG(x)", 2, target="另一项")]
    peers = [verified("definition", SOURCE, 3, target="来源"),
             verified("definition", GRAIN, 4, target="粒度"),
             verified("filter", REQUIRED, 6, target="约束")]
    text = f"{FORMULA}\nAVG(x)\n{SOURCE}\n{GRAIN}\n## WHERE 过滤条件\n{REQUIRED}"
    variants, ambiguous = document_variants(formulas + peers, text, {}, {})
    assert ambiguous == peers
    for variant in variants:
        assert variant.ambiguous and not variant.peers
        assert not variant.evidence.required_filters
        assert not variant.evidence.source_tables and not variant.evidence.grain_columns
    assert not build(formulas + peers, text).docs
    assert all(c.blocker_code == "AMBIGUOUS_SIBLING_OWNER" for c in formulas + peers)


def test_explicit_line_owns_generic_filter_and_matching_object_owns_table():
    text = f"{FORMULA}\nAVG(x)\n{SOURCE}\n## WHERE 过滤条件\n{REQUIRED}"
    item = receipt(filters=[required_at("L5")])
    first = verified("formula", FORMULA, items=[item], raw=text)
    second = verified("formula", "AVG(x)", 2, target="另一项")
    peer = verified("filter", REQUIRED, 5, target="约束")
    table = verified("definition", SOURCE, 3, target="来源", object="另一项")
    variants, ambiguous = document_variants([first, second, peer, table], text, {}, {})
    assert not ambiguous
    assert variants[0].peers == [peer] and variants[1].peers == [table]
    assert not any(c.filter_mismatch or c.ambiguous for c in variants)
    assert variants[0].evidence.required_filters == ["order_status = 'PAID'"]
    assert not variants[1].evidence.required_filters


def test_equivalent_formulas_share_one_owner_and_combine_receipts():
    first = verified("formula", "SUM(x)")
    second = verified("formula", "美元价差 = SUM(x)", 2)
    peer = verified("definition", SOURCE, 3, target="来源")
    text = f"SUM(x)\n美元价差 = SUM(x)\n{SOURCE}"
    (variant,), ambiguous = document_variants([first, second, peer], text, {}, {})
    assert variant.claim is second and variant.corroborating == [first]
    assert variant.peers == [peer] and not ambiguous
    assert extract_sql_variant_evidence(first, [second, peer], text)[0].source_tables == [TABLE]


@pytest.mark.parametrize("extra,code", [("物理粒度为 finished_time", "GRAIN_MISMATCH"),
                                        ("来源表 ods.other_tbl", "MULTI_SOURCE_UNSUPPORTED")])
def test_conflicting_declarations_require_review(extra, code):
    claims = sections() + [verified("definition", extra, 18)]
    text = TEXT + extra
    (variant,), _ = document_variants(claims, text, {}, {})
    if code == "GRAIN_MISMATCH":
        assert variant.explicit_grain_invalid
    else:
        assert variant.evidence.source_tables == [TABLE, "ods.other_tbl"]
        assert code in {b.code for b in prove_sql_variant(variant.evidence, CATALOG).blockers}
    assert not build(claims, text).docs
    assert claims[0].blocker_code == code


def test_one_receipt_with_multiple_sources_remains_compiler_limited():
    text = f"{FORMULA}\n{SOURCE}\n来源表 ods.other_tbl\n{GRAIN}"
    item = receipt(source_tables=[TABLE, "ods.other_tbl"], grain_columns=["item_num"])
    parent = verified("formula", FORMULA, raw=text, items=[item])
    plan = build([parent], text)
    assert plan.assets[parent.ref].kind == "pending_metric"


def test_excluded_note_does_not_suppress_required_predicates():
    note = verified("boundary", "补充说明", 2)
    claims = sections() + [note]
    (variant,), _ = document_variants(claims, TEXT.replace("## 涉及表", "补充说明"), {}, {},
                                     excluded_spans={"美元价差": {("a", "v1", 1, 8)}})
    assert note not in variant.peers
    assert variant.evidence.required_filters == ["order_status = 'PAID'"]
    assert not variant.filter_mismatch


def test_excluded_note_only_row_is_not_an_uncovered_filter():
    parent = verified("formula", FORMULA)
    raw = "| — | 示例 |"
    peer = verified("filter", raw, 3)
    text = f"{FORMULA}\n## WHERE 过滤条件\n{raw}"
    for claims in ([parent, peer], [parent]):
        (variant,), _ = document_variants(claims, text, {3: next(peer.spans())}, {},
                                         excluded_spans={"美元价差": {("a", "v1", 3, 3)}})
        assert not variant.peers and not variant.filter_facts and not variant.filter_mismatch


def test_fingerprint_and_offsets_limit_what_a_persisted_source_can_prove():
    parent = verified("formula", FORMULA)
    peer = verified("definition", f"来源表 {TABLE} 和 ods.other_tbl", 2)
    source = peer.sources[0]
    source.anchor.update(start_offset=1, end_offset=1 + len(TABLE))
    source.fingerprint = evidence_fingerprint(source.anchor, TABLE)
    doc = f"{FORMULA}\n`{TABLE}` 和 ods.other_tbl"
    (variant,), _ = document_variants([parent, peer], doc, {}, {})
    assert variant.evidence.source_tables == [TABLE]
    source.fingerprint = "0" * 64
    (variant,), _ = document_variants([parent, peer], doc, {}, {})
    assert not variant.peers and not variant.evidence.source_tables


def test_process_dimension_contributes_without_becoming_an_orphan():
    claims = sections()
    peer = claims[4]
    peer.statement = Narrative(statement_type="process", target="维度", business_domain="统计",
                               applicable_scope="不适用", assertion=DIMENSION)
    peer.sources[0].rules = [dict(fingerprint=semantic_fingerprint(peer.statement))]
    plan = build(claims, TEXT)
    assert peer.ref == claims[0].ref and plan.assets[peer.ref].kind == "metric"


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("value", [SOURCE, GRAIN, REQUIRED, DIMENSION])
def test_competing_claims_for_same_row_are_not_resolved_by_visit_order(reverse, value):
    first = verified("formula", FORMULA)
    second = verified("formula", "AVG(x)", 2, target="另一项")
    kind = "filter" if value == REQUIRED else "definition"
    peers = [verified(kind, value, 3, target=c.statement.target) for c in (first, second)]
    if reverse:
        peers.reverse()
    claims = [first, second, *peers]
    text = f"{FORMULA}\nAVG(x)\n{value}"
    variants, ambiguous = document_variants(claims, text, {}, {})
    assert ambiguous == peers
    assert all(c.ambiguous and not c.evidence.required_filters for c in variants)
    assert not build(claims, text).docs
    assert all(c.blocker_code == "AMBIGUOUS_SIBLING_OWNER" for c in claims)


def test_multiline_division_numerator_only_formula_is_rejected():
    expr = "SUM(o_price_gap_cny)\n/ SUM(c2u_bank_rate)"
    doc = f"{expr}\n{SOURCE}\n{GRAIN}"
    parent = verified("formula", "SUM(o_price_gap_cny)", 1, raw=expr)
    parent.sources[0].anchor["end_line"] = 2
    parent.sources[0].fingerprint = evidence_fingerprint(
        parent.sources[0].anchor, "SUM(o_price_gap_cny)\n/ SUM(c2u_bank_rate)"
    )
    rejected = []
    variants, _ = document_variants([parent], doc, {}, {}, rejected=rejected)
    assert not variants and parent in rejected


def test_offset_sliced_composite_grain_does_not_prove_single_grain():
    for doc, line_no, slice_text in (
        (f"{FORMULA}\n{SOURCE}\n## 物理粒度\nitem_num, order_status", 4, "item_num"),
        (f"{FORMULA}\n{SOURCE}\n物理粒度为 item_num, order_status", 3, "物理粒度为 item_num"),
    ):
        parent = verified("formula", FORMULA, 1)
        tbl = verified("definition", SOURCE, 2)
        grain_peer = verified("definition", "物理粒度为 item_num", line_no, grain="item_num")
        src = grain_peer.sources[0]
        start = doc.splitlines()[line_no - 1].index(slice_text)
        src.anchor.update(start_offset=start, end_offset=start + len(slice_text))
        src.fingerprint = evidence_fingerprint(src.anchor, slice_text)
        (variant,), _ = document_variants([parent, tbl, grain_peer], doc, {}, {})
        assert variant.explicit_grain_invalid
        assert not variant.evidence.grain_columns


def test_blocked_mapping_without_table_name_blocks_text_fallback():
    doc = f"{FORMULA}\n{SOURCE}"
    parent = verified("formula", FORMULA, 1)
    peer = verified("definition", SOURCE, 2)
    peer.sources[0].rules[0]["mention_ids"] = ["m1"]
    peer.sources[0].mentions = [
        dict(mention_id="m1", physical_candidates=[dict(physical_mapping_blocked=True)])
    ]
    (variant,), _ = document_variants([parent, peer], doc, {}, {})
    assert not variant.evidence.source_tables


@pytest.mark.parametrize(
    "cue", ["剔除 order_status = 'CANCELLED'", "不计入 order_status = 'CANCELLED'"]
)
def test_exclusion_cues_never_become_positive_required_filters(cue):
    doc = f"{FORMULA}\n{SOURCE}\n{GRAIN}\n{cue}"
    parent = verified("formula", FORMULA, 1)
    tbl = verified("definition", SOURCE, 2)
    gr = verified("definition", GRAIN, 3, grain="item_num")
    exc = verified("filter", cue, 4)
    (variant,), _ = document_variants([parent, tbl, gr, exc], doc, {}, {})
    assert not variant.evidence.required_filters
    assert variant.unresolved_exclusions == [cue]


def test_unverified_and_continuation_after_where_triggers_mismatch():
    doc = (
        f"{FORMULA}\n{SOURCE}\n{GRAIN}\n"
        "WHERE order_status = 'PAID'\nAND finished_time > '2025-01-01'"
    )
    parent = verified("formula", FORMULA, 1)
    tbl = verified("definition", SOURCE, 2)
    gr = verified("definition", GRAIN, 3, grain="item_num")
    flt = verified("filter", "order_status = 'PAID'", 4)
    (variant,), _ = document_variants([parent, tbl, gr, flt], doc, {}, {})
    assert variant.filter_mismatch


def test_verified_filter_lines_example_row_does_not_drop_mandatory_duplicate():
    from semantica_agent.modules.distillation.verified_variant_evidence import verified_filter_lines

    ex_row = "| order_status = 'PAID' | 时间筛选(值仅示例) |"
    req_row = "| order_status = 'PAID' | 必须执行 |"
    doc = f"## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n{ex_row}\n{req_row}"
    peer = verified("filter", ex_row, 4)
    peer.sources[0].anchor["end_line"] = 5
    peer.sources[0].fingerprint = evidence_fingerprint(
        peer.sources[0].anchor, f"{ex_row}\n{req_row}"
    )
    assert verified_filter_lines(peer, doc) == {4}
